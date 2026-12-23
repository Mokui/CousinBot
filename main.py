import os
import asyncio
import logging
import shutil
import subprocess
import sys
import traceback
import urllib.parse

from dotenv import load_dotenv
import discord
from discord.ext import commands
import yt_dlp

logging.basicConfig(level=logging.INFO)
print("=== Démarrage du bot ===")

load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')
if not TOKEN:
    raise SystemExit("❌ DISCORD_TOKEN introuvable : mets-le dans le fichier .env")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIES_FILE = os.path.join(BASE_DIR, 'cookies.txt')

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


def find_ffmpeg():
    """Cherche ffmpeg : FFMPEG_PATH dans le .env, puis le PATH, puis l'ancien dossier."""
    candidates = [
        os.getenv('FFMPEG_PATH'),
        shutil.which('ffmpeg'),
        r'C:\Users\Mokui\Documents\ffmpeg-2025-01-02-git-0457aaf0d3-essentials_build\bin\ffmpeg.exe',
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise SystemExit("❌ ffmpeg introuvable : mets FFMPEG_PATH=C:\\chemin\\vers\\ffmpeg.exe dans le .env")


FFMPEG_EXECUTABLE = find_ffmpeg()
print(f"[LOG] ffmpeg : {FFMPEG_EXECUTABLE}")
USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'

# Options yt-dlp pour UNE vidéo (on ne télécharge rien, on récupère juste l'URL du flux)
YDL_OPTIONS = {
    'format': 'bestaudio/best',
    'noplaylist': True,
    'quiet': True,
    'no_warnings': True,
    'default_search': 'ytsearch',  # "!play nom de la musique" marche aussi
    'source_address': '0.0.0.0',
    'http_headers': {'User-Agent': USER_AGENT},
}
# Options pour une playlist : on liste juste les vidéos, sans les extraire une par une (rapide)
PLAYLIST_YDL_OPTIONS = {
    'noplaylist': False,
    'extract_flat': 'in_playlist',
    'quiet': True,
    'ignoreerrors': True,
}
if os.path.exists(COOKIES_FILE):
    YDL_OPTIONS['cookiefile'] = COOKIES_FILE
    PLAYLIST_YDL_OPTIONS['cookiefile'] = COOKIES_FILE

# File d'attente : URLs de pages YouTube (pas les URLs de flux, qui expirent)
song_queue = []

# Fichiers audio glissés-déposés dans Discord : ffmpeg les lit directement depuis le CDN Discord
AUDIO_EXTS = {'.mp3', '.wav', '.ogg', '.opus', '.flac', '.m4a', '.aac', '.wma', '.webm', '.mp4', '.mov', '.mkv'}
ATTACHMENT_PREFIX = 'fichier:'  # marque une pièce jointe Discord dans la file d'attente


def audio_attachment(ctx):
    """Première pièce jointe audio/vidéo du message, ou None."""
    for a in ctx.message.attachments:
        if (a.content_type or '').startswith(('audio/', 'video/')) or \
                os.path.splitext(a.filename)[1].lower() in AUDIO_EXTS:
            return a
    return None


def attachment_info(url):
    name = urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(url).path))
    return {
        'title': os.path.splitext(name)[0] or 'fichier',
        'file_url': url,
        'webpage_url': ATTACHMENT_PREFIX + url,
    }


def _extract(url, opts):
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    # Recherche texte ("ytsearch") -> on prend le premier résultat
    if info and 'entries' in info and opts.get('noplaylist'):
        entries = [e for e in info['entries'] if e]
        info = entries[0] if entries else None
    return info


async def extract_info(url, opts=YDL_OPTIONS):
    """yt-dlp est bloquant : on le lance dans un thread pour ne pas figer le bot."""
    return await asyncio.to_thread(_extract, url, opts)


class YtdlpAudio(discord.FFmpegPCMAudio):
    """yt-dlp télécharge le flux et le passe à ffmpeg par un pipe ; ffmpeg ne fait que décoder.

    Donner directement l'URL du flux à ffmpeg ne marche plus pour certaines vidéos :
    YouTube répond 403 à ffmpeg alors que le téléchargeur de yt-dlp passe.
    """

    def __init__(self, page_url):
        cmd = [sys.executable, '-m', 'yt_dlp', '-q', '--no-warnings', '--no-playlist',
               '-f', YDL_OPTIONS['format'], '-o', '-', page_url]
        if os.path.exists(COOKIES_FILE):
            cmd[-1:-1] = ['--cookies', COOKIES_FILE]
        self._ytdlp = subprocess.Popen(cmd, stdout=subprocess.PIPE)
        super().__init__(self._ytdlp.stdout, pipe=True, options='-vn', executable=FFMPEG_EXECUTABLE)

    def cleanup(self):
        if self._ytdlp.poll() is None:
            self._ytdlp.kill()
        super().cleanup()


def make_source(info):
    if info.get('file_url'):
        return discord.FFmpegPCMAudio(
            info['file_url'],
            before_options='-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 10',
            options='-vn',
            executable=FFMPEG_EXECUTABLE,
        )
    return YtdlpAudio(info.get('webpage_url') or info['url'])


async def ensure_voice(ctx):
    """Assure que le bot est bien connecté au salon vocal de l'utilisateur."""
    if ctx.voice_client and ctx.voice_client.is_connected():
        return ctx.voice_client

    if not ctx.author.voice:
        await ctx.send("T'es même pas dans un canal vocal, cousin.")
        return None

    try:
        vc = await ctx.author.voice.channel.connect(timeout=15, reconnect=True)
        print(f"[LOG] Connecté au channel {ctx.author.voice.channel.name}")
        return vc
    except Exception as e:
        print(f"[ERROR] Connexion vocale échouée: {e}")
        traceback.print_exc()
        await ctx.send(f"❌ Impossible de rejoindre: {e}")
        return None


async def start_playing(ctx, info):
    """Lance un son ; à la fin, enchaîne automatiquement sur la file d'attente."""
    vc = ctx.voice_client
    if not vc or not vc.is_connected():
        return

    def after(error):
        if error:
            print(f"[ERROR] Lecture: {error}")
        asyncio.run_coroutine_threadsafe(play_next(ctx), bot.loop)

    vc.play(make_source(info), after=after)
    await ctx.send(f"Lecture de : **{info.get('title')}**")
    print(f"[LOG] Lecture de: {info.get('title')}")


async def play_next(ctx):
    """Joue le prochain son de la file d'attente."""
    vc = ctx.voice_client
    if not vc or not vc.is_connected():
        song_queue.clear()
        return
    if vc.is_playing() or vc.is_paused():
        return

    while song_queue:
        song_url = song_queue.pop(0)
        try:
            if song_url.startswith(ATTACHMENT_PREFIX):
                await start_playing(ctx, attachment_info(song_url[len(ATTACHMENT_PREFIX):]))
                return
            info = await extract_info(song_url)
            if not info or not info.get('url'):
                raise ValueError("pas de flux audio")
            await start_playing(ctx, info)
            return
        except Exception as e:
            print(f"[ERROR] {song_url}: {e}")
            await ctx.send(f"Il m'a saoulé j'ai viré ce son la: {song_url} , mon couz'")

    await ctx.send("C'est finit mon gâté, tu veux plus de sons? BAH TU DEMANDES VOILAAA")


@bot.event
async def on_ready():
    print(f"✅ Connecté en tant que {bot.user}")


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"Il manque un truc mon frérot : `!{ctx.command.name} <url>`")
    elif isinstance(error, commands.CommandNotFound):
        return
    else:
        print(f"[ERROR] !{ctx.command}: {error}")
        traceback.print_exception(type(error), error, error.__traceback__)


@bot.command(name="join")
async def join(ctx):
    if ctx.voice_client and ctx.author.voice and ctx.voice_client.channel != ctx.author.voice.channel:
        await ctx.voice_client.move_to(ctx.author.voice.channel)
    if await ensure_voice(ctx):
        await ctx.send("J'suis dans ton vocal frère. Calmes toi mnt ")


@bot.command(name="leave")
async def leave(ctx):
    if ctx.voice_client:
        song_queue.clear()
        await ctx.voice_client.disconnect(force=True)
        await ctx.send("Azy je trace, des poutous partout")
    else:
        await ctx.send("Jsuis meme pas là mon gâté!")


@bot.command(name="play")
async def play(ctx, *, url: str):
    vc = await ensure_voice(ctx)
    if not vc:
        return

    try:
        info = await extract_info(url)
    except yt_dlp.utils.DownloadError as e:
        print(f"[ERROR] yt-dlp: {e}")
        if "Sign in" in str(e) or "not available on this app" in str(e):
            await ctx.send("eh mon gars ton site il me laisse pas regarder. Jvais serrer.")
        else:
            await ctx.send(f"Erreur lors de la lecture : {e}")
        return

    if not info or not info.get('url'):
        await ctx.send("Impossible de lire cette vidéo")
        return
    if (info.get("age_limit") or 0) >= 18:
        await ctx.send("Wesh ma gueule: ta vidéo a une restriction d'âge. J'suis pas majeur tavu")
        return

    vc = ctx.voice_client
    if not vc:
        return
    if vc.is_playing() or vc.is_paused():
        # !play remplace le son en cours : on le met en tête de file puis on coupe,
        # le callback "after" lancera la suite.
        song_queue.insert(0, info.get('webpage_url') or url)
        vc.stop()
        return

    try:
        await start_playing(ctx, info)
    except Exception as e:
        traceback.print_exc()
        await ctx.send(f"❌ Erreur ffmpeg: {e}")


@bot.command(name="playfile")
async def playfile(ctx):
    """Joue un fichier audio glissé-déposé dans le message de la commande."""
    attachment = audio_attachment(ctx)
    if not attachment:
        if ctx.message.attachments:
            await ctx.send("C'est pas un son ton fichier là frérot. Mets-moi un mp3, un wav, un ogg...")
        else:
            await ctx.send("Glisse-moi un fichier audio dans le message avec `!playfile`, mon gâté")
        return

    vc = await ensure_voice(ctx)
    if not vc:
        return
    info = attachment_info(attachment.url)
    if vc.is_playing() or vc.is_paused():
        # comme !play : remplace le son en cours, le callback "after" lance la suite
        song_queue.insert(0, info['webpage_url'])
        vc.stop()
        return
    try:
        await start_playing(ctx, info)
    except Exception as e:
        traceback.print_exc()
        await ctx.send(f"❌ Erreur ffmpeg: {e}")


@bot.command(name="playlist")
async def playlist(ctx, url: str):
    vc = await ensure_voice(ctx)
    if not vc:
        return
    try:
        info = await extract_info(url, PLAYLIST_YDL_OPTIONS)
    except Exception as e:
        await ctx.send(f"Azy ya un probleme: {e}")
        return

    entries = [e for e in (info or {}).get('entries') or [] if e and e.get('url')]
    if not entries:
        await ctx.send("Ya R, nada, que dalle, rien trouvé. Bisous")
        return

    song_queue.extend(e['url'] for e in entries)
    await ctx.send(f"Oké tranquille, je t'ai mis {len(entries)} sons dans ta playlist, installes-toi le sang de ma veine.")
    await play_next(ctx)


@bot.command(name="add")
async def add(ctx, *, url: str):
    try:
        info = await extract_info(url)
    except Exception as e:
        await ctx.send(f"Azy y'a eu un bug : {e}")
        return
    if not info:
        await ctx.send("Ya R, nada, que dalle, rien trouvé. Bisous")
        return
    song_queue.append(info.get('webpage_url') or url)
    await ctx.send(f"J'te l'ai mis sous le coude mon cousin: **{info.get('title')}**. Il passe après le son en cours 🔥")

    vc = ctx.voice_client
    if vc and vc.is_connected() and not vc.is_playing() and not vc.is_paused():
        await play_next(ctx)


@bot.command(name="next")
async def nextsong(ctx):
    vc = ctx.voice_client
    if vc and (vc.is_playing() or vc.is_paused()):
        # stop() déclenche le callback "after" qui lance le son suivant
        vc.stop()
        await ctx.send("Okay, prochain Son, mon gadjo le sang")
    else:
        await ctx.send("J'ai que tchi. Plus rien mon gars")


@bot.command(name="pause")
async def pause(ctx):
    vc = ctx.voice_client
    if vc and vc.is_playing():
        vc.pause()
        await ctx.send("Oké j'arrête?")
    else:
        await ctx.send("Ya rien qui joue là, tié con ou quoi?")


@bot.command(name="resume")
async def resume(ctx):
    vc = ctx.voice_client
    if vc and vc.is_paused():
        vc.resume()
        await ctx.send("Ah oké je remet alors mon frerot.")
    else:
        await ctx.send("Y'a rien a remettre, y'a pas de son mon gâté. LES OREILLES C'EST COMME LE CUL...")


@bot.command(name="stop")
async def stop(ctx):
    vc = ctx.voice_client
    if vc:
        song_queue.clear()
        vc.stop()
        await ctx.send("Jié mis une tempête mon gâté, j'ai tout viré, t'inquietes meme pas.")
        await vc.disconnect()
        await ctx.send("Bisous le S.")
    else:
        await ctx.send("Tié est fada toi? ya rien en cours mon frerot")


@bot.command(name='commands')
async def commands_help(ctx):
    help_message = """
    **Commandes possibles avec le cousin:**
    `!join` - Tu fais venir le couz dans le tchat
    `!leave` - Le couz en a marre donc il se barre
    `!play <url ou recherche>` - Demandes au couz une musique Youtube, il a pas besoin d'etre deja sur le chat, il te rejoint tkt pas mon gâté
    `!playlist <url>` - Demandes au couz une playlist Youtube, il arrive avec sa platine il va te mettre bien. tié un tigre toi.
    `!add <url ou recherche>` - Le couz te met le prochain son sous le coude
    `!playfile` + un fichier audio glissé dans le message - Le couz passe ton son perso
    `!stop` - Bah le couz il dégomme la sono
    `!pause` - On met sa douce main caleuse sur la platine
    `!resume` - Il enleve sa paluche de gorille de la platine
    `!next` - Le couz il tej le son qui est en train de jouer. Oui.
    `!cringe` - Le couz il cringe pour toi
    """
    await ctx.send(help_message)


@bot.command(name="cringe")
async def cringe(ctx):
    gif_url = "https://media0.giphy.com/media/v1.Y2lkPTc5MGI3NjExZnpuZWlnNGFob3RoMHFxaXhwOThkYWxyeTZzcmdtdTdvNGIwNXU5ZiZlcD12MV9pbnRlcm5hbF9naWZfYnlfaWQmY3Q9Zw/fPgUmix9paUZHN3aj0/giphy.gif"
    await ctx.send("T'es génant frérot. Stop en fait.")
    embed = discord.Embed()
    embed.set_image(url=gif_url)
    await ctx.send(embed=embed)


bot.run(TOKEN, log_handler=None)

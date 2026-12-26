#!/usr/bin/env python3
import base64
import gzip
import io
import itertools
import json
import math
import os
import sys
import re
import shutil
import struct
import subprocess
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional, Tuple, List, Dict

# Third-party imports (auto-installs any that are missing)
def _is_installed(module_name: str) -> bool:
    """Check whether a module is importable without actually importing it into this namespace."""
    try:
        __import__(module_name)
        return True
    except ImportError:
        return False


def _pip_install(package: str) -> bool:
    """Install a package with this interpreter's pip, using --break-system-packages. Returns True on success."""
    print(f"Missing dependency '{package}' — installing...")
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--break-system-packages", package],
            check=True,
            capture_output=True,
            text=True,
        )
        return True
    except subprocess.CalledProcessError as e:
        print(f"  Failed to install '{package}': {e.stderr.strip() if e.stderr else e}")
        return False
    except OSError as e:
        print(f"  Could not run pip: {e}")
        return False


_REQUIRED_DEPS = [
    ("PIL", "pillow"),
    ("mutagen", "mutagen"),
]

_deps_ok = True
for _module_name, _package in _REQUIRED_DEPS:
    if not _is_installed(_module_name):
        if not _pip_install(_package):
            _deps_ok = False

if not _deps_ok:
    print("Error: one or more required libraries could not be installed automatically.")
    print("Try manually: pip install pillow mutagen --break-system-packages")
    sys.exit(1)

try:
    from PIL import Image, ImageChops, ImageOps, ImageSequence
    from mutagen import File as MutagenFile
    from mutagen.flac import FLAC, Picture as FlacPicture
    from mutagen.apev2 import APEv2
    from mutagen.id3 import ID3, APIC, Frames, ID3NoHeaderError
    from mutagen.easyid3 import EasyID3
    from mutagen.mp4 import MP4, MP4Cover
except ImportError as e:
    print(f"Error: Missing required library even after install attempt: {e}")
    print("Try manually: pip install pillow mutagen --break-system-packages")
    sys.exit(1)


class MediaExtensions:
    AUDIO = {'.mp3', '.flac', '.wav', '.m4a', '.ogg', '.opus', '.aac', '.ape'}
    VIDEO = {'.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', '.webm', '.m4v'}
    IMAGE = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.tif', '.tiff'}
    LOSSLESS_AUDIO = {'.flac', '.wav', '.ape'}
    
    @classmethod
    def is_audio(cls, filepath: Path) -> bool:
        return filepath.suffix.lower() in cls.AUDIO
    
    @classmethod
    def is_video(cls, filepath: Path) -> bool:
        return filepath.suffix.lower() in cls.VIDEO
    
    @classmethod
    def is_image(cls, filepath: Path) -> bool:
        return filepath.suffix.lower() in cls.IMAGE


class PathUtils:
    @staticmethod
    def ensure_output_dir(base_dir: Path, subfolder: str = "Output") -> Path:
        output_dir = base_dir / subfolder
        output_dir.mkdir(exist_ok=True)
        return output_dir
    
    @staticmethod
    def get_valid_path(prompt: str = "Enter path: ") -> Path:
        while True:
            path_str = input(prompt).strip().strip("'\"")
            if not path_str:
                print("Error: Path cannot be empty.")
                continue
            path = Path(os.path.expanduser(path_str)).resolve()
            if path.exists():
                return path
            print("Error: Path not found.")
    
    @staticmethod
    def get_directory(prompt: str = "Directory: ") -> Path:
        while True:
            path = PathUtils.get_valid_path(prompt)
            if path.is_dir():
                return path
            print("Error: Not a directory.")
    
    @staticmethod
    def sanitize_filename(name: str) -> str:
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip()
        return name if name.strip('.') else '_'
    
    @staticmethod
    def ensure_unique(path: Path) -> Path:
        candidate, counter = path, 1
        while os.path.lexists(candidate):
            candidate = path.with_name(f"{path.stem}_{counter}{path.suffix}")
            counter += 1
        return candidate
    
    @staticmethod
    def output_name(source: Path, files: List[Path], suffix: str) -> str:
        """Name for a converted file; sources that differ only by extension keep it in the name"""
        clash = sum(f.stem == source.stem for f in files) > 1
        return f"{source.stem} ({source.suffix[1:]}){suffix}" if clash else f"{source.stem}{suffix}"


class AudioMetadata:
    # Tag names in formats that mutagen's "easy" interface does not cover (WAV, APE, WMA)
    OTHER_KEYS = {
        'artist': ('TPE1', 'Artist', 'Author'),
        'album': ('TALB', 'Album', 'WM/AlbumTitle'),
        'albumartist': ('TPE2', 'Album Artist', 'WM/AlbumArtist'),
        'title': ('TIT2', 'Title'),
        'genre': ('TCON', 'Genre', 'WM/Genre'),
        'date': ('TDRC', 'Year', 'WM/Year'),
        'tracknumber': ('TRCK', 'Track', 'WM/TrackNumber'),
        'discnumber': ('TPOS', 'Disc', 'WM/PartOfSet'),
    }
    
    def __init__(self, filepath: Path):
        self.filepath = filepath
        self.audio = self._load_audio()
    
    def _load_audio(self):
        try:
            return MutagenFile(self.filepath, easy=True)
        except Exception:
            return None
    
    def get(self, field: str, default: Optional[str] = None) -> Optional[str]:
        if not self.audio:
            return default
        for key in (field, *self.OTHER_KEYS.get(field, ())):
            try:
                value = self.audio[key]
            except (KeyError, ValueError):
                continue
            if isinstance(value, list):
                value = value[0] if value else ''
            # ID3 and APE values join multiple entries with NUL
            value = str(value).split('\0')[0].strip()
            if value:
                return value
        return default


class FileScanner:
    @staticmethod
    def scan(directory: Path, extensions: set, recursive: bool = False) -> List[Path]:
        if directory.is_file():
            return [directory] if directory.suffix.lower() in extensions else []
        pattern = "**/*" if recursive else "*"
        return sorted(f for f in directory.glob(pattern) if f.suffix.lower() in extensions and f.is_file())
    
    @staticmethod
    def scan_audio(directory: Path, recursive: bool = False) -> List[Path]:
        return FileScanner.scan(directory, MediaExtensions.AUDIO, recursive)
    
    @staticmethod
    def scan_video(directory: Path, recursive: bool = False) -> List[Path]:
        return FileScanner.scan(directory, MediaExtensions.VIDEO, recursive)
    
    @staticmethod
    def scan_image(directory: Path, recursive: bool = False) -> List[Path]:
        return FileScanner.scan(directory, MediaExtensions.IMAGE, recursive)


class UserInput:
    @staticmethod
    def yes_no(prompt: str, default: bool = False) -> bool:
        resp = input(f"{prompt} ({'Y/n' if default else 'y/N'}): ").strip().lower()
        return resp in {'y', 'yes'} if resp else default
    
    @staticmethod
    def choice(prompt: str, options: dict) -> str:
        print(prompt)
        for key, desc in options.items():
            print(f"  {key}: {desc}")
        while True:
            c = input("Enter choice: ").strip()
            if c in options:
                return c
            print(f"Invalid. Choose: {', '.join(options.keys())}")
    
    @staticmethod
    def number(prompt: str, min_val: float = None, max_val: float = None) -> float:
        while True:
            try:
                val = float(input(prompt).strip())
                if not math.isfinite(val):
                    raise ValueError
                if min_val is not None and val < min_val:
                    print(f"Must be >= {min_val}")
                    continue
                if max_val is not None and val > max_val:
                    print(f"Must be <= {max_val}")
                    continue
                return val
            except ValueError:
                print("Enter a valid number.")


def get_key():
    """Get single keypress from terminal"""
    import termios
    import tty
    
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        # One read returns a whole escape sequence, so a lone Esc does not block
        data = os.read(fd, 8)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
    
    if data in (b'\x1b[A', b'\x1bOA'):
        return 'UP'
    if data in (b'\x1b[B', b'\x1bOB'):
        return 'DOWN'
    if data[:1] in (b'\r', b'\n'):
        return 'ENTER'
    if data[:1] in (b'\x03', b''):  # Ctrl+C or closed terminal
        return 'CTRL_C'
    return data.decode(errors='replace')


def clear():
    os.system('clear')


def check_ffmpeg():
    return bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))


def run_ffmpeg(*args, out: Path):
    """Run ffmpeg, writing out. On failure, delete the partial file and raise ffmpeg's error."""
    done = False
    error = ''
    try:
        r = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', *map(str, args), str(out)],
                           capture_output=True, text=True, errors='replace')
        done, error = r.returncode == 0, r.stderr.strip()
    finally:
        if not done:
            out.unlink(missing_ok=True)
    if not done:
        raise RuntimeError(error.splitlines()[-1] if error else "ffmpeg failed")


def ffprobe(filepath: Path, entries: str, *options) -> dict:
    r = subprocess.run(['ffprobe', '-v', 'error', *options, '-show_entries', entries, '-of', 'json', str(filepath)],
                       capture_output=True, text=True, errors='replace', timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr.strip().splitlines() or ["ffprobe failed"])[-1])
    return json.loads(r.stdout or '{}')


# libopus rejects "side" surround layouts, so map each source to the nearest layout it accepts
OPUS_LAYOUTS = 'aformat=channel_layouts=mono|stereo|3.0|quad|5.0|5.1|6.1|7.1'


def _codec_args(filepath: Path) -> List[str]:
    """Encoder settings that match the source codec, bit rate and bit depth."""
    info = ffprobe(filepath, 'stream=codec_name,sample_fmt,channels,bit_rate:format=bit_rate', '-select_streams', 'a:0')
    if not info.get('streams'):
        raise RuntimeError("no audio stream")
    stream = info['streams'][0]
    codec = stream.get('codec_name', '')
    if codec.startswith('pcm_'):
        return ['-c:a', codec]
    if codec in ('flac', 'alac') and 'sample_fmt' in stream:
        return ['-c:a', codec, '-sample_fmt', stream['sample_fmt']]
    encoders = {'mp3': 'libmp3lame', 'opus': 'libopus', 'vorbis': 'libvorbis', 'aac': 'aac'}
    args = ['-c:a', encoders[codec]] if codec in encoders else []
    bit_rate = stream.get('bit_rate') or info.get('format', {}).get('bit_rate')
    if bit_rate and codec != 'ape':
        bit_rate = int(bit_rate)
        if codec == 'opus':
            bit_rate = min(bit_rate, 256000 * stream.get('channels', 2))
        args += ['-b:a', str(bit_rate)]
    return args


# ============================================================================
# TOOL 1-3: MUSIC ORGANIZERS
# ============================================================================

class MusicOrganizer:
    def __init__(self, base_dir: Path):
        self.base_dir = base_dir
        self.stats = {'moved': 0, 'skipped': 0, 'failed': 0}
    
    def by_artist(self, recursive: bool = False):
        files = FileScanner.scan_audio(self.base_dir, recursive)
        if not files:
            print("No audio files found.")
            return
        
        print(f"Organizing {len(files)} files by Artist > Album...")
        for f in files:
            try:
                meta = AudioMetadata(f)
                artist = meta.get('artist')
                album = meta.get('album')
                
                if not artist or not album:
                    print(f"Skip {f.name} - missing metadata")
                    self.stats['skipped'] += 1
                    continue
                
                dest = self.base_dir / PathUtils.sanitize_filename(artist) / PathUtils.sanitize_filename(album)
                dest.mkdir(parents=True, exist_ok=True)
                dest_path = dest / f.name
                
                if dest_path.exists():
                    self.stats['skipped'] += 1
                    continue
                
                f.rename(dest_path)
                print(f"OK {f.name} -> {artist}/{album}/")
                self.stats['moved'] += 1
            except Exception as e:
                print(f"ERR {f.name}: {e}")
                self.stats['failed'] += 1
        
        print(f"\nMoved: {self.stats['moved']} | Skipped: {self.stats['skipped']} | Failed: {self.stats['failed']}")
    
    def by_album(self):
        files = FileScanner.scan_audio(self.base_dir, False)
        if not files:
            print("No audio files found.")
            return
        
        print(f"Organizing {len(files)} files by Album...")
        for f in files:
            try:
                meta = AudioMetadata(f)
                album = meta.get('album', 'No Album')
                dest = self.base_dir / PathUtils.sanitize_filename(album)
                dest.mkdir(exist_ok=True)
                dest_path = dest / f.name
                
                if not dest_path.exists():
                    f.rename(dest_path)
                    print(f"OK {f.name} -> {album}/")
                    self.stats['moved'] += 1
                else:
                    self.stats['skipped'] += 1
            except Exception as e:
                print(f"ERR {f.name}: {e}")
                self.stats['failed'] += 1
        
        print(f"\nMoved: {self.stats['moved']} | Skipped: {self.stats['skipped']}")
    
    def by_genre(self):
        files = FileScanner.scan_audio(self.base_dir, False)
        if not files:
            print("No audio files found.")
            return
        
        print(f"Organizing {len(files)} files by Genre > Artist > Album...")
        for f in files:
            try:
                meta = AudioMetadata(f)
                artist = meta.get('artist')
                album = meta.get('album')
                genre = meta.get('genre', 'No Genre')
                
                if not artist or not album:
                    dest = self.base_dir / 'No Genre'
                else:
                    dest = self.base_dir / PathUtils.sanitize_filename(genre) / PathUtils.sanitize_filename(artist) / PathUtils.sanitize_filename(album)
                
                dest.mkdir(parents=True, exist_ok=True)
                dest_path = dest / f.name
                
                if not dest_path.exists():
                    f.rename(dest_path)
                    print(f"OK {f.name}")
                    self.stats['moved'] += 1
                else:
                    self.stats['skipped'] += 1
            except Exception as e:
                print(f"ERR {f.name}: {e}")
                self.stats['failed'] += 1
        
        print(f"\nMoved: {self.stats['moved']} | Skipped: {self.stats['skipped']}")


# ============================================================================
# TOOL 4: SORT ALBUM BY DISC
# ============================================================================

def organize_by_disc(directory: Path):
    files = FileScanner.scan_audio(directory, False)
    if not files:
        print("No audio files found.")
        return
    
    print(f"Organizing {len(files)} files by disc number...")
    moved = 0
    for f in files:
        try:
            meta = AudioMetadata(f)
            disc = meta.get('discnumber', 'Unknown CD')
            
            if disc and disc != 'Unknown CD':
                disc_num = disc.split('/')[0] if '/' in disc else disc
                folder_name = f"CD{disc_num}"
            else:
                folder_name = 'Unknown CD'
            
            dest = directory / folder_name
            dest.mkdir(exist_ok=True)
            dest_path = dest / f.name
            
            if not dest_path.exists():
                f.rename(dest_path)
                print(f"OK {f.name} -> {folder_name}/")
                moved += 1
        except Exception as e:
            print(f"ERR {f.name}: {e}")
    
    print(f"\nMoved: {moved} files")


# ============================================================================
# TOOL 5: CHANGE AUDIO VOLUME
# ============================================================================

def adjust_volume(files: List[Path], percent: float, output: Path):
    """Scale the amplitude by a signed percentage: -50 halves it, 100 doubles it."""
    output.mkdir(exist_ok=True)
    factor = 1 + percent / 100
    ok, fail = 0, 0
    for f in files:
        try:
            ext = f.suffix.lower()
            # ffmpeg cannot write APE, so those become FLAC
            out = output / (PathUtils.output_name(f, files, '.flac') if ext == '.ape' else f.name)
            codec = ['-c:a', 'flac'] if ext == '.ape' else _codec_args(f)
            cover = ['-map', '0:v?', '-c:v', 'copy', '-disposition:v', 'attached_pic'] \
                    if ext in {'.mp3', '.flac', '.m4a'} else []
            run_ffmpeg('-i', f, '-map', '0:a:0', *cover, '-af', f'volume={factor:.6f}', *codec, out=out)
            print(f"OK {f.name} ({percent:+g}%)")
            ok += 1
        except Exception as e:
            print(f"ERR {f.name}: {e}")
            fail += 1
    print(f"\nProcessed: {ok} | Failed: {fail}")


# ============================================================================
# TOOL 6: COMPARE AUDIO SPECTROGRAMS
# ============================================================================

def compare_audio_spectrograms(file1: Path, file2: Path):
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        import numpy as np
        
        # Check if librosa is available
        try:
            import librosa
            import librosa.display
        except ImportError:
            print("Error: librosa not installed.")
            print("Install: pip install librosa --break-system-packages")
            return
        
        print("Generating spectrograms (this may take a moment)...")
        
        fig, axs = plt.subplots(2, 1, figsize=(10, 8))
        
        for i, (filepath, ax) in enumerate(zip([file1, file2], axs)):
            try:
                # Keep the native rate: librosa's default of 22050 Hz hides everything above 11 kHz
                y, sr = librosa.load(str(filepath), sr=None, duration=8*60)
                hop = max(512, len(y) // 4000)
                D = librosa.amplitude_to_db(np.abs(librosa.stft(y, hop_length=hop)), ref=np.max)
                img = librosa.display.specshow(D, sr=sr, hop_length=hop, x_axis='time', y_axis='log', ax=ax)
                ax.set_title(filepath.name)
                plt.colorbar(img, ax=ax, format="%+2.0f dB")
            except Exception as e:
                print(f"Error processing {filepath.name}: {e}")
                return
        
        plt.tight_layout()
        
        desktop = Path.home() / "Desktop"
        if not desktop.exists():
            desktop = Path.home()
        
        output = desktop / "comparison.png"
        plt.savefig(output)
        print(f"\nComparison saved to: {output}")
        
    except ImportError as e:
        print(f"Error: Missing library: {e}")
        print("Install: pip install matplotlib librosa --break-system-packages")


# ============================================================================
# TOOL 7: CONVERT AUDIO TO OPUS
# ============================================================================

def convert_opus(files: List[Path], lossless: bool, output: Path):
    output.mkdir(exist_ok=True)
    target = 448 if lossless else 320
    files = [f for f in files if f.suffix.lower() != '.opus']
    if not files:
        print("Nothing to convert: all files are already Opus.")
        return
    ok, fail = 0, 0
    for f in files:
        try:
            streams = ffprobe(f, 'stream=channels', '-select_streams', 'a:0').get('streams')
            if not streams:
                raise RuntimeError("no audio stream")
            # libopus accepts at most 256 kbit/s per channel
            bitrate = min(target, 256 * streams[0]['channels'])
            out = output / PathUtils.output_name(f, files, '.opus')
            run_ffmpeg('-i', f, '-map', '0:a:0', '-af', OPUS_LAYOUTS, '-c:a', 'libopus',
                       '-b:a', f'{bitrate}k', '-vbr', 'on', out=out)
            print(f"OK {f.name} -> {out.name} ({bitrate}k)")
            ok += 1
        except Exception as e:
            print(f"ERR {f.name}: {e}")
            fail += 1
    print(f"\nConverted: {ok} | Failed: {fail}")


# ============================================================================
# TOOL 8: SPLIT ALBUM BY CUE SHEET
# ============================================================================

def split_lossless_album(filepath: Path):
    # Accept a directory — auto-detect the lossless file inside it
    if filepath.is_dir():
        candidates = FileScanner.scan(filepath, MediaExtensions.LOSSLESS_AUDIO)
        if not candidates:
            print(f"No lossless audio file found in: {filepath}")
            return
        if len(candidates) > 1:
            print("Multiple lossless files found — please specify the file directly:")
            for c in candidates:
                print(f"  {c}")
            return
        filepath = candidates[0]

    base_name = filepath.stem
    directory = filepath.parent

    # 1. Exact stem match: E.flac → E.cue
    cue_file = directory / f"{base_name}.cue"

    # 2. Fallback: any single .cue file in the same directory
    if not cue_file.exists():
        cue_candidates = list(directory.glob("*.cue"))
        if len(cue_candidates) == 1:
            cue_file = cue_candidates[0]
        elif len(cue_candidates) > 1:
            print(f"Multiple CUE files found in {directory} — please rename one to match {base_name}.cue")
            return

    if not cue_file.exists():
        print(f"No CUE file found: {base_name}.cue")
        return
    
    print(f"Splitting {filepath.name} using {cue_file.name}...")

    tracks = _parse_cue(cue_file)
    
    # A CUE sheet can cover several audio files; use the tracks that belong to this one
    if len({t['file'] for t in tracks}) > 1:
        tracks = [t for t in tracks if Path(t['file'].replace('\\', '/')).stem.lower() == base_name.lower()]
    if not any(t['audio'] for t in tracks):
        print("ERR Could not find any audio tracks for this file in the CUE sheet.")
        return

    ext = filepath.suffix.lower()
    if ext == '.wav':
        codec = _codec_args(filepath)
    else:
        # APE cannot be written by ffmpeg, so it becomes FLAC. Re-encoding rather than copying
        # gives each track its own sample count, so players show the right duration.
        ext = '.flac'
        codec = ['-c:a', 'flac', '-compression_level', '0', '-map', '0:v?', '-c:v', 'copy',
                 '-disposition:v', 'attached_pic']

    output_dir = filepath.parent / base_name
    output_dir.mkdir(exist_ok=True)

    ok, fail = 0, 0
    for i, track in enumerate(tracks):
        if not track['audio']:
            continue
        num = track['number']
        out = output_dir / f"{num:02d} - {PathUtils.sanitize_filename(track['tags']['title'])}{ext}"
        try:
            if 'start' not in track:
                raise ValueError("no INDEX 01 in the CUE sheet")
            # -ss before -i makes output timestamps start at 0, so the end is given as a duration
            seek = ['-ss', track['start']]
            end = next((t['start'] for t in tracks[i + 1:] if 'start' in t), None)
            if end is not None:
                seek += ['-t', end - track['start']]
            tags = [arg for key, value in track['tags'].items() for arg in ('-metadata', f'{key}={value}')]
            run_ffmpeg(*seek, '-i', filepath, '-map', '0:a:0', *codec, *tags, '-metadata', 'cuesheet=', out=out)
            print(f"OK  {out.name}")
            ok += 1
        except Exception as e:
            print(f"ERR Track {num}: {e}")
            fail += 1

    print(f"\nSplit: {ok} | Failed: {fail}")
    print(f"Output: {output_dir}")


def _parse_cue(cue_file: Path) -> List[Dict]:
    """Parse a CUE sheet into track dicts with their source file, start time in seconds and tags."""
    # CUE files are often latin-1 encoded
    for encoding in ('utf-8-sig', 'latin-1'):
        try:
            text = cue_file.read_text(encoding=encoding)
            break
        except UnicodeDecodeError:
            continue

    tracks: List[Dict] = []
    album: Dict[str, str] = {}
    source = ''
    fields = {'TITLE': ('album', 'title'), 'PERFORMER': ('album_artist', 'artist'),
              'REM DATE': ('date', 'date'), 'REM GENRE': ('genre', 'genre'), 'ISRC': ('', 'isrc')}

    for line in text.splitlines():
        line = line.strip()
        if m := re.match(r'FILE\s+(?:"(.*)"|(\S+))', line, re.IGNORECASE):
            source = m.group(1) or m.group(2)
        elif m := re.match(r'TRACK\s+(\d+)\s+(\S+)', line, re.IGNORECASE):
            tracks.append({'number': int(m.group(1)), 'audio': m.group(2).upper() == 'AUDIO',
                           'file': source, 'tags': {}})
        elif m := re.match(r'(TITLE|PERFORMER|ISRC|REM\s+DATE|REM\s+GENRE)\s+(.+)', line, re.IGNORECASE):
            album_key, track_key = fields[re.sub(r'\s+', ' ', m.group(1).upper())]
            value = m.group(2).strip().strip('"').strip()
            if value:
                (tracks[-1]['tags'] if tracks else album)[track_key if tracks else album_key] = value
        elif tracks and (m := re.match(r'INDEX\s+01\s+(\d+):(\d+):(\d+)', line, re.IGNORECASE)):
            # MM:SS:FF, with 75 frames per second
            mm, ss, ff = map(int, m.groups())
            tracks[-1]['start'] = mm * 60 + ss + ff / 75.0
            tracks[-1]['file'] = source

    for track in tracks:
        tags = {'title': f"Track {track['number']}", **album, **track['tags'], 'track': str(track['number'])}
        if 'artist' not in tags and 'album_artist' in tags:
            tags['artist'] = tags['album_artist']
        track['tags'] = tags
    return tracks


# ============================================================================
# TOOL 9: ADD COVER ART
# ============================================================================

COVER_EXTS = {'.mp3', '.flac', '.m4a', '.opus', '.ogg'}


def _load_cover(thumb: Path) -> FlacPicture:
    """Read an image as front-cover art, converting anything but JPEG and PNG to JPEG."""
    data = thumb.read_bytes()
    with Image.open(thumb) as img:
        fmt, size = img.format, img.size
        if fmt not in ('JPEG', 'PNG'):
            buffer = io.BytesIO()
            img.convert('RGB').save(buffer, 'JPEG', quality=95)
            data, fmt = buffer.getvalue(), 'JPEG'
    pic = FlacPicture()
    pic.type = 3
    pic.mime = f'image/{fmt.lower()}'
    pic.width, pic.height = size
    pic.depth = 24
    pic.data = data
    return pic


def _set_cover(f: Path, pic: FlacPicture):
    """Replace the front cover of an audio file, leaving its other pictures and tags alone."""
    ext = f.suffix.lower()
    if ext == '.mp3':
        try:
            tags = ID3(f)
            version = 4 if tags.version[1] == 4 else 3
        except ID3NoHeaderError:
            tags, version = ID3(), 3
        others = [p for p in tags.getall('APIC') if p.type != 3]
        cover = APIC(encoding=0, mime=pic.mime, type=3, desc='Cover', data=pic.data)
        tags.setall('APIC', others + [cover])
        if version == 3:
            tags.update_to_v23()
        tags.save(f, v2_version=version)
    elif ext == '.flac':
        audio = FLAC(f)
        others = [p for p in audio.pictures if p.type != 3]
        audio.clear_pictures()
        for picture in others + [pic]:
            audio.add_picture(picture)
        audio.save()
    elif ext == '.m4a':
        audio = MP4(f)
        kind = MP4Cover.FORMAT_PNG if pic.mime == 'image/png' else MP4Cover.FORMAT_JPEG
        audio['covr'] = [MP4Cover(pic.data, imageformat=kind)]
        audio.save()
    else:
        audio = MutagenFile(f)
        others = [p for p in audio.get('metadata_block_picture', [])
                  if FlacPicture(base64.b64decode(p)).type != 3]
        audio['metadata_block_picture'] = others + [base64.b64encode(pic.write()).decode('ascii')]
        audio.save()


def add_thumbnails(files: List[Path], thumb: Path):
    pic = _load_cover(thumb)
    ok, fail, skipped = 0, 0, 0
    
    for f in files:
        if f.suffix.lower() not in COVER_EXTS:
            print(f"SKIP {f.name} (covers are not supported in {f.suffix.lower()})")
            skipped += 1
            continue
        try:
            _set_cover(f, pic)
            print(f"OK {f.name}")
            ok += 1
        except Exception as e:
            print(f"ERR {f.name}: {e}")
            fail += 1
    print(f"\nProcessed: {ok} | Skipped: {skipped} | Failed: {fail}")


# ============================================================================
# TOOL 10: REMOVE AUDIO FROM VIDEOS
# ============================================================================

def remove_video_audio(files: List[Path], output: Path):
    output.mkdir(exist_ok=True)
    ok, fail = 0, 0
    for f in files:
        try:
            run_ffmpeg('-i', f, '-map', '0:v', '-map', '0:s?', '-map', '0:t?', '-c', 'copy', out=output / f.name)
            print(f"OK {f.name}")
            ok += 1
        except Exception as e:
            print(f"ERR {f.name}: {e}")
            fail += 1
    print(f"\nProcessed: {ok} | Failed: {fail}")


# ============================================================================
# TOOL 11: REMOVE METADATA
# ============================================================================

def _orientation_exif(orientation: int) -> bytes:
    """A minimal EXIF block that holds only the orientation, so photos stay upright."""
    exif = Image.Exif()
    exif[0x0112] = orientation
    return exif.tobytes()


def _strip_jpeg(data: bytes, orientation: int) -> bytes:
    """Drop EXIF, XMP, IPTC, comments and trailing data; the compressed image is copied as is."""
    out = bytearray(b'\xff\xd8')
    exif = _orientation_exif(orientation) if orientation != 1 else b''
    exif = b'\xff\xe1' + struct.pack('>H', len(exif) + 2) + exif if exif else b''
    i = 2
    while True:
        while data[i:i+2] == b'\xff\xff':
            i += 1
        if data[i] != 0xFF:
            raise ValueError("damaged JPEG")
        marker = data[i+1]
        if marker != 0xE0 and exif:
            out += exif
            exif = b''
        if marker == 0xD9:
            return bytes(out + b'\xff\xd9')
        end = i + 2 + struct.unpack_from('>H', data, i + 2)[0]
        body = data[i+4:end]
        if marker == 0xDA:
            # Compressed data runs to the next marker that is not a stuffed byte or a restart
            end = re.compile(rb'\xff[^\x00\xd0-\xd7\xff]').search(data, end).start()
        keep = {0xE0: body.startswith(b'JFIF\0'), 0xE2: body.startswith(b'ICC_PROFILE\0'),
                0xEE: body.startswith(b'Adobe')}
        if keep.get(marker, not (0xE0 <= marker <= 0xEF or marker == 0xFE)):
            out += data[i:end]
        i = end


def _strip_png(data: bytes, orientation: int) -> bytes:
    """Drop text, EXIF, time and provenance chunks; image data is copied as is."""
    out = bytearray(data[:8])
    i = 8
    while True:
        length, kind = struct.unpack_from('>I4s', data, i)
        end = i + 12 + length
        if end > len(data):
            raise ValueError("damaged PNG")
        if kind not in (b'tEXt', b'zTXt', b'iTXt', b'eXIf', b'tIME', b'caBX'):
            out += data[i:end]
        if kind == b'IHDR' and orientation != 1:
            chunk = b'eXIf' + _orientation_exif(orientation).removeprefix(b'Exif\0\0')
            out += struct.pack('>I', len(chunk) - 4) + chunk + struct.pack('>I', zlib.crc32(chunk))
        if kind == b'IEND':
            return bytes(out)
        i = end


def _strip_webp(data: bytes, orientation: int) -> bytes:
    """Drop EXIF and XMP chunks and clear their flags; image data is copied as is."""
    out = bytearray()
    exif = _orientation_exif(orientation) if orientation != 1 else b''
    i, total = 12, 8 + struct.unpack_from('<I', data, 4)[0]
    while i + 8 <= min(total, len(data)):
        kind, length = struct.unpack_from('<4sI', data, i)
        chunk = bytearray(data[i:i + 8 + length + length % 2])
        if kind == b'VP8X':
            chunk[8] = chunk[8] & ~0x0C | (0x08 if exif else 0)
        if kind not in (b'EXIF', b'XMP '):
            out += chunk
        i += 8 + length + length % 2
    if exif:
        out += b'EXIF' + struct.pack('<I', len(exif)) + exif + b'\0' * (len(exif) % 2)
    return b'RIFF' + struct.pack('<I', len(out) + 4) + b'WEBP' + bytes(out)


def _strip_gif(data: bytes, orientation: int) -> bytes:
    """Drop comments and XMP; frames, timing and looping are copied as is."""
    def skip_blocks(i: int) -> int:
        while data[i]:
            i += data[i] + 1
        return i + 1

    def table_size(flags: int) -> int:
        return 3 << ((flags & 7) + 1) if flags & 0x80 else 0

    i = 13 + table_size(data[10])
    out = bytearray(data[:i])
    while data[i] != 0x3B:
        start = i
        if data[i] == 0x2C:
            i = skip_blocks(i + 11 + table_size(data[i+9]))
            keep = True
        elif data[i] == 0x21:
            label, name = data[i+1], data[i+3:i+14]
            i = skip_blocks(i + 2)
            keep = label != 0xFE and (label != 0xFF or name in (b'NETSCAPE2.0', b'ANIMEXTS1.0', b'ICCRGBG1012'))
        else:
            raise ValueError("damaged GIF")
        if keep:
            out += data[start:i]
    return bytes(out + b'\x3b')


def _strip_tiff(data: bytes, orientation: int) -> bytes:
    """Rewrite every page with only the tags that the image needs, using lossless compression."""
    pages = []
    with Image.open(io.BytesIO(data)) as img:
        for page in ImageSequence.Iterator(img):
            if max(page.tag_v2.get(258, (1,))) > 8 and len(page.getbands()) > 1:
                raise ValueError("TIFF with more than 8 bits per colour channel is not supported")
            info = {key: page.info[key] for key in ('icc_profile', 'dpi') if key in page.info}
            compression = {'raw': None, 'group3': 'group3', 'group4': 'group4', 'packbits': 'packbits',
                           'tiff_lzw': 'tiff_lzw'}.get(page.info.get('compression', 'raw'), 'tiff_adobe_deflate')
            page = page.copy()
            page.info = info
            page.encoderinfo = {'compression': compression, **info}
            pages.append(page)
    options = dict(pages[0].encoderinfo)
    if orientation != 1:
        options['tiffinfo'] = {0x0112: orientation}
    buffer = io.BytesIO()
    pages[0].save(buffer, 'TIFF', save_all=True, append_images=pages[1:], **options)
    return buffer.getvalue()


def _frames(data: bytes, first_only: bool):
    with Image.open(io.BytesIO(data)) as img:
        for frame in ImageSequence.Iterator(img):
            yield frame.size, frame.convert('RGBA').tobytes() if frame.mode in ('P', 'PA') else frame.tobytes()
            if first_only:
                return


def _replace_file(f: Path, temp: Path):
    """Move a finished temp file over the original, keeping its permissions."""
    shutil.copymode(f, temp)
    os.replace(temp, f)


def _temp_beside(f: Path) -> Path:
    fd, name = tempfile.mkstemp(dir=f.parent, prefix='.media-tools-', suffix=f.suffix)
    os.close(fd)
    return Path(name)


def _clean_image(f: Path):
    """Strip an image's metadata without re-encoding it. The file is only replaced if the pixels match."""
    data = f.read_bytes()
    with Image.open(io.BytesIO(data)) as img:
        fmt = img.format
        orientation = img.getexif().get(0x0112, 1)
    if orientation not in range(1, 9):
        orientation = 1
    if fmt == 'BMP':
        return
    strippers = {'JPEG': _strip_jpeg, 'MPO': _strip_jpeg, 'PNG': _strip_png, 'WEBP': _strip_webp,
                 'GIF': _strip_gif, 'TIFF': _strip_tiff}
    if fmt not in strippers:
        raise ValueError(f"{fmt} images are not supported")
    try:
        clean = strippers[fmt](data, orientation)
    except (IndexError, AttributeError, struct.error):
        raise ValueError(f"damaged {fmt}") from None

    first_only = fmt == 'MPO'
    for before, after in itertools.zip_longest(_frames(data, first_only), _frames(clean, first_only)):
        if before != after:
            raise ValueError("cleaned copy does not match the original, file left unchanged")

    temp = _temp_beside(f)
    try:
        temp.write_bytes(clean)
        _replace_file(f, temp)
    finally:
        temp.unlink(missing_ok=True)


def _clean_video(f: Path):
    """Rewrite a video's container without its metadata; streams are copied, not re-encoded."""
    entries = 'stream=index,codec_type:stream_tags=language,filename,mimetype:' \
              'stream_disposition=attached_pic:format=duration'
    before = ffprobe(f, entries)
    # Cover pictures and data streams (GPS tracks, for example) are left out
    kept = [s for s in before.get('streams', [])
            if s.get('codec_type') in ('video', 'audio', 'subtitle', 'attachment')
            and not s.get('disposition', {}).get('attached_pic')]
    if not kept:
        raise RuntimeError("no video or audio streams")

    args = ['-i', f]
    for stream in kept:
        args += ['-map', f"0:{stream['index']}"]
    args += ['-c', 'copy', '-map_metadata', '-1', '-fflags', '+bitexact']
    for number, stream in enumerate(kept):
        for key, value in stream.get('tags', {}).items():
            args += [f'-metadata:s:{number}', f'{key.lower()}={value}']
    if f.suffix.lower() in {'.mp4', '.m4v', '.mov'}:
        args += ['-movflags', '+faststart']

    temp = _temp_beside(f)
    try:
        run_ffmpeg(*args, out=temp)
        after = ffprobe(temp, entries)
        durations = [float(info.get('format', {}).get('duration', 0)) for info in (before, after)]
        if len(after.get('streams', [])) != len(kept) or abs(durations[0] - durations[1]) > 1:
            raise RuntimeError("cleaned copy does not match the original, file left unchanged")
        _replace_file(f, temp)
    finally:
        temp.unlink(missing_ok=True)


def remove_metadata(files: List[Path]):
    ok, fail = 0, 0
    for f in files:
        try:
            if MediaExtensions.is_image(f):
                _clean_image(f)
            else:
                _clean_video(f)
            print(f"OK {f.name}")
            ok += 1
        except Exception as e:
            print(f"ERR {f.name}: {e}")
            fail += 1
    print(f"\nProcessed: {ok} | Failed: {fail}")


# ============================================================================
# TOOL 12: ROTATE VIDEOS
# ============================================================================

def rotate_videos(files: List[Path], mode: str, output: Path):
    """mode: '1'=90°, '2'=180°, '3'=270°, '4'=mirror"""
    output.mkdir(exist_ok=True)
    vf_map = {
        '1': ('transpose=1', '90°'),
        '2': ('hflip,vflip', '180°'),
        '3': ('transpose=2', '270°'),
        '4': ('hflip',       'mirror'),
    }
    if mode not in vf_map:
        print("Invalid choice")
        return

    vf, label = vf_map[mode]
    prefix = 'mirrored' if mode == '4' else 'rotated'
    ok, fail = 0, 0
    for f in files:
        try:
            ext = f.suffix.lower()
            if ext == '.webm':
                quality = ['-c:v', 'libvpx-vp9', '-crf', '24', '-b:v', '0', '-row-mt', '1']
            elif ext in {'.avi', '.wmv', '.flv'}:
                quality = ['-q:v', '3']
            else:
                quality = ['-c:v', 'libx264', '-crf', '18']
            run_ffmpeg('-i', f, '-map', '0:V:0', '-map', '0:a?', '-map', '0:s?', '-vf', vf, *quality,
                       '-c:a', 'copy', '-c:s', 'copy', out=output / f"{prefix}_{f.name}")
            print(f"OK {f.name} ({label})")
            ok += 1
        except Exception as e:
            print(f"ERR {f.name}: {e}")
            fail += 1
    print(f"\nProcessed: {ok} | Failed: {fail}")


# ============================================================================
# TOOL 13: DETECT PLAYBACK SAMPLE RATE
# ============================================================================

def monitor_sample_rate():
    print("Monitoring audio sample rate (Ctrl+C to stop)...")
    print("Note: This requires PulseAudio or PipeWire")
    
    if not shutil.which('pactl'):
        print("Error: pactl not found")
        return
    
    try:
        while True:
            try:
                result = subprocess.run(['pactl', 'list', 'sink-inputs'],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                      env={**os.environ, 'LC_ALL': 'C'})
                
                for line in result.stdout.splitlines():
                    if 'Sample Specification' in line:
                        spec = line.split(':')[1].strip()
                        parts = spec.split()
                        if len(parts) > 2:
                            rate = parts[2].replace("Hz", "")
                            print(f"\r{f'Current sample rate: {rate} Hz':<40}", end='', flush=True)
                            break
                else:
                    print(f"\r{'No audio stream detected':<40}", end='', flush=True)
                
                time.sleep(1)
            except Exception as e:
                print(f"\nError: {e}")
                break
    except KeyboardInterrupt:
        print("\n\nStopped monitoring")


# ============================================================================
# TOOL 14: RESIZE IMAGE
# ============================================================================

def _save_image(img: Image.Image, output: Path, source: Image.Image):
    """Save an edited image at high quality, keeping the source's colour profile and EXIF."""
    options = {}
    if source.info.get('icc_profile'):
        options['icc_profile'] = source.info['icc_profile']
    exif = source.getexif()
    if exif:
        options['exif'] = exif
    if output.suffix.lower() in {'.jpg', '.jpeg', '.webp'}:
        options['quality'] = 95
    if output.suffix.lower() in {'.jpg', '.jpeg'} and img.mode not in ('L', 'RGB', 'CMYK'):
        img = img.convert('RGB')
    img.save(output, **options)


def scale_image(input_path: Path, output: Path, w: Optional[int], h: Optional[int], mode: str):
    if (mode == 'fit' and not (w or h)) or (mode != 'fit' and not (w and h)) or min(w or 1, h or 1) < 1:
        raise ValueError("enter a width or height of at least 1")
    
    with Image.open(input_path) as original:
        source = ImageOps.exif_transpose(original)
        img = source
        # Palette and 1-bit images cannot be resampled smoothly
        if img.mode == 'P':
            img = img.convert('RGBA' if 'transparency' in img.info else 'RGB')
        elif img.mode == '1':
            img = img.convert('L')
        ow, oh = img.size
        
        if mode == 'fit':
            scale = min(w/ow if w else math.inf, h/oh if h else math.inf)
            scaled = img.resize((max(1, round(ow*scale)), max(1, round(oh*scale))), Image.LANCZOS)
        elif mode == 'fill':
            scaled = ImageOps.fit(img, (w, h), Image.LANCZOS)
        else:
            scaled = img.resize((w, h), Image.LANCZOS)
        
        output.parent.mkdir(parents=True, exist_ok=True)
        _save_image(scaled, output, source)
        return scaled.size


# ============================================================================
# TOOL 15: SORT MEDIA BY RESOLUTION
# ============================================================================

def organize_by_resolution(directory: Path):
    print("Scanning files...")
    images = FileScanner.scan_image(directory, False)
    videos = FileScanner.scan_video(directory, False)
    all_files = images + videos
    
    if not all_files:
        print("No media files found.")
        return
    
    print(f"Found {len(all_files)} files. Analyzing...")
    res_map = {}
    bucket = 200
    
    for f in all_files:
        try:
            if MediaExtensions.is_image(f):
                with Image.open(f) as img:
                    w, h = img.size
            elif MediaExtensions.is_video(f):
                streams = ffprobe(f, 'stream=width,height', '-select_streams', 'v:0').get('streams')
                if not streams:
                    print(f"  SKIP {f.name}: no video stream")
                    continue
                w, h = streams[0]['width'], streams[0]['height']
            else:
                continue
            
            bw = ((w + bucket - 1) // bucket) * bucket
            bh = ((h + bucket - 1) // bucket) * bucket
            key = f"{bw}x{bh}"
            
            if key not in res_map:
                res_map[key] = []
            res_map[key].append(f)
            print(f"  {f.name} -> {w}x{h} -> {key}")
        except Exception as e:
            print(f"  ERR {f.name}: {e}")
    
    print(f"\nOrganizing into {len(res_map)} groups...")
    for res, files in res_map.items():
        folder = directory / res
        folder.mkdir(exist_ok=True)
        for f in files:
            try:
                if os.path.lexists(folder / f.name):
                    print(f"SKIP {f.name}: already exists in {res}")
                    continue
                f.rename(folder / f.name)
            except Exception as e:
                print(f"ERR moving {f.name}: {e}")
    print("Done!")


# ============================================================================
# TOOL 16: CROP IMAGE BORDERS
# ============================================================================

def _content_box(img: Image.Image) -> Optional[Tuple[int, int, int, int]]:
    """Bounding box of everything that differs from the top-left pixel's colour."""
    has_alpha = 'A' in img.getbands() or 'transparency' in img.info
    img = img.convert('RGBA' if has_alpha else 'RGB')
    corner = img.getpixel((0, 0))
    if has_alpha and corner[3] == 0:
        return img.getchannel('A').getbbox()
    diff = ImageChops.difference(img, Image.new(img.mode, img.size, corner))
    diff = ImageChops.add(diff, diff, 2.0, -100)
    return diff.getbbox(alpha_only=False)


def crop_images(files: List[Path], output: Path):
    output.mkdir(exist_ok=True)
    ok, none, fail = 0, 0, 0
    for f in files:
        try:
            with Image.open(f) as original:
                if getattr(original, 'is_animated', False):
                    raise ValueError("animated and multi-page images are not supported")
                img = ImageOps.exif_transpose(original)
                bbox = _content_box(img)
                if bbox and bbox != (0, 0, *img.size):
                    _save_image(img.crop(bbox), output / f.name, img)
                    print(f"OK {f.name}")
                    ok += 1
                else:
                    shutil.copy2(f, output / f.name)
                    print(f"-- {f.name} (no border, copied unchanged)")
                    none += 1
        except Exception as e:
            print(f"ERR {f.name}: {e}")
            fail += 1
    print(f"\nCropped: {ok} | No border: {none} | Failed: {fail}")


# ============================================================================
# TOOL 17: VIEW METADATA
# ============================================================================

def _print_duration(info: dict):
    try:
        mins, secs = divmod(int(float(info['format']['duration'])), 60)
        print(f"Duration: {mins:02d}:{secs:02d}")
    except (KeyError, ValueError):
        print("Duration: unknown")


def view_metadata(filepath: Path):
    print(f"\n{'='*60}")
    print(f"File: {filepath.name}")
    print('='*60)
    
    try:
        if MediaExtensions.is_audio(filepath):
            meta = AudioMetadata(filepath)
            for field in ['artist', 'album', 'title', 'genre', 'date', 'tracknumber', 'discnumber']:
                val = meta.get(field)
                if val:
                    print(f"{field.title()}: {val}")
            _print_duration(ffprobe(filepath, 'format=duration'))
        
        elif MediaExtensions.is_video(filepath):
            data = ffprobe(filepath, 'stream=width,height,codec_name:format=duration')
            for stream in data.get('streams', []):
                if 'width' in stream:
                    print(f"Resolution: {stream['width']}x{stream['height']}")
                if 'codec_name' in stream:
                    print(f"Codec: {stream['codec_name']}")
            _print_duration(data)
        
        elif MediaExtensions.is_image(filepath):
            with Image.open(filepath) as img:
                print(f"Resolution: {img.size[0]}x{img.size[1]}")
                print(f"Format: {img.format} ({img.mode})")
                exif = img.getexif()
                fields = {'Camera make': exif.get(0x010F), 'Camera model': exif.get(0x0110),
                          'Date taken': exif.get_ifd(0x8769).get(0x9003), 'Software': exif.get(0x0131)}
                for label, val in fields.items():
                    if val:
                        print(f"{label}: {str(val).strip()}")
                if exif.get_ifd(0x8825):
                    print("GPS location: present")
        else:
            print("Error: not a recognised media file")
    except Exception as e:
        print(f"Error: {e}")


# ============================================================================
# TOOL 18: CONVERT VIDEO TO WEBM
# ============================================================================

def _webm_quality_params(quality_percent: int):
    """Convert quality percentage to VP9 CRF + target bitrate."""
    crf = int(63 - (quality_percent / 100.0 * 59))
    if quality_percent >= 90:
        bitrate = "2M"
    elif quality_percent >= 70:
        bitrate = "1.5M"
    elif quality_percent >= 50:
        bitrate = "1M"
    elif quality_percent >= 30:
        bitrate = "512k"
    else:
        bitrate = "256k"
    return crf, bitrate


def convert_to_webm(files: List[Path], quality_percent: int, output: Path):
    output.mkdir(exist_ok=True)
    crf, bitrate = _webm_quality_params(quality_percent)
    ok, fail = 0, 0
    for f in files:
        try:
            out = output / PathUtils.output_name(f, files, '.webm')
            run_ffmpeg(
                '-i', f,
                '-c:v', 'libvpx-vp9',
                '-crf', crf,
                '-b:v', bitrate,
                '-speed', '4',
                '-tile-columns', '2',
                '-frame-parallel', '1',
                '-threads', '0',
                '-row-mt', '1',
                '-c:a', 'libopus',
                '-af', OPUS_LAYOUTS,
                '-b:a', '128k',
                out=out,
            )
            in_mb  = f.stat().st_size / 1048576
            out_mb = out.stat().st_size / 1048576
            pct    = (out_mb - in_mb) / in_mb * 100 if in_mb else 0
            print(f"OK {f.name} -> {out.name}  ({in_mb:.1f} MB -> {out_mb:.1f} MB, {pct:+.0f}%)")
            ok += 1
        except Exception as e:
            print(f"ERR {f.name}: {e}")
            fail += 1
    print(f"\nConverted: {ok} | Failed: {fail}")


# ============================================================================
# TOOL 19: EXTRACT VIDEO FRAMES
# ============================================================================

def extract_frames(video_path: Path):
    output_dir = PathUtils.ensure_unique(video_path.parent / f"{video_path.stem}_frames")
    output_dir.mkdir()

    print(f"Extracting frames from: {video_path.name}")
    print(f"Output dir:             {output_dir}\n")

    # ffmpeg reads % in the path as a frame number, so double it
    pattern = str(output_dir).replace('%', '%%') + '/frame_%06d.png'
    r = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(video_path), '-map', '0:V:0',
                        '-fps_mode', 'vfr', pattern], capture_output=True, text=True, errors='replace')

    frames = sum(1 for _ in output_dir.glob("frame_*.png"))
    if r.returncode == 0:
        print(f"OK  {frames} frame(s) saved to {output_dir}")
    else:
        print(f"ERR {(r.stderr.strip().splitlines() or ['ffmpeg failed'])[-1]}")
        if frames:
            print(f"    {frames} frame(s) were saved before the error")
        else:
            output_dir.rmdir()


# ============================================================================
# TOOL 20: FIND HDR VIDEOS
# ============================================================================

def _detect_hdr_type(filepath: Path) -> Optional[str]:
    """Return HDR type string, or None if SDR."""
    # HDR10+ metadata is only visible on decoded frames, so read the first one
    info = ffprobe(filepath, 'stream=codec_tag_string,color_transfer,color_primaries:'
                   'stream_side_data=side_data_type:frame_side_data=side_data_type:frame=',
                   '-select_streams', 'v:0', '-read_intervals', '%+#1')
    return _classify_hdr(info)


def _classify_hdr(info: dict) -> Optional[str]:
    stream = next(iter(info.get('streams', [])), {})
    side_data = ' '.join(
        item.get('side_data_type', '')
        for part in [stream, *info.get('frames', [])]
        for item in part.get('side_data_list', [])
    ).lower()
    transfer = stream.get('color_transfer', 'unknown')

    if 'dovi' in side_data or 'dolby' in side_data or stream.get('codec_tag_string') in ('dvh1', 'dvhe', 'dva1', 'dvav', 'dav1'):
        return "Dolby Vision"
    if 'smpte2094-40' in side_data or 'hdr10+' in side_data:
        return "HDR10+"
    if transfer == 'smpte2084':
        return "HDR10"
    if transfer == 'arib-std-b67':
        return "HLG (Hybrid Log-Gamma)"
    # bt2020-10 and bt2020-12 are SDR transfers, so only an untagged file is doubtful
    if stream.get('color_primaries') == 'bt2020' and transfer in ('unknown', 'reserved'):
        return "Possible HDR (bt2020)"
    return None


def find_hdr_videos(directory: Path, recursive: bool = False):
    files = FileScanner.scan_video(directory, recursive)
    if not files:
        print("No video files found.")
        return

    print(f"Scanning {len(files)} video file(s)...\n")
    found = 0
    for i, f in enumerate(files, 1):
        print(f"\rChecking {i}/{len(files)}...", end='', flush=True)
        try:
            hdr_type = _detect_hdr_type(f)
        except Exception as e:
            print(f"\r{f'ERR {f.name}: {e}':<60}")
            continue
        if hdr_type:
            found += 1
            print(f"\r[HDR FOUND] {hdr_type:<26}  {f.name}")
            print(f"            {f}")

    print(f"\r{'':60}")  # clear progress line
    print(f"\nScan complete — {found} HDR file(s) found out of {len(files)} scanned.")


# ============================================================================
# RECOVER DATE
# Forensic date recovery for files from dead/recovered drives.
# Renames files as MM-DD-YYYY_originalname.ext using the best date found.
# Year-only confidence uses 00-00-YYYY so uncertain files are identifiable.
#
# Strategies (in priority order):
#  1. EXIF DateTimeOriginal / DateTimeDigitized
#  2. Embedded thumbnail EXIF (survives many stripping tools)
#  3. XMP metadata block (survives independently of EXIF)
#  4. EXIF DateTime (last change), then a raw scan for MakerNotes date strings
#  5. Filename-embedded date patterns
#  6. Video container (MP4 mvhd, AVI IDIT, ffprobe creation_time)
#  7. Audio ID3 / mutagen tags
#  8. PDF CreationDate
#  9. Office Open-XML and OpenDocument properties
# 10. EXIF Model -> device release year floor
# 11. JPEG quantization table -> camera fingerprint floor
# 12. Filesystem timestamp (filtered: skips timestamps from the recovery onwards)
# 13. Drive-era fallback (last resort, year-only)
# ============================================================================

import zipfile
from datetime import datetime, timedelta
from enum import IntEnum

try:
    import fitz
    HAS_PYMUPDF = True
except ImportError:
    HAS_PYMUPDF = False

class DatePrecision(IntEnum):
    UNKNOWN = 0
    YEAR    = 1
    MONTH   = 2
    FULL    = 3


class DateResult:
    def __init__(self, dt: datetime, precision: DatePrecision, source: str):
        self.dt        = dt
        self.precision = precision
        self.source    = source

    def prefix(self) -> str:
        """Return the filename prefix: MM-DD-YYYY or 00-00-YYYY for year-only."""
        if self.precision == DatePrecision.FULL:
            return self.dt.strftime("%m-%d-%Y")
        elif self.precision == DatePrecision.MONTH:
            return self.dt.strftime("%m-00-%Y")
        else:
            return f"00-00-{self.dt.year}"


# Device database: (substring_in_make_model_lower, release_year, latest_year, label)
_DEVICE_DB = [
    ("iphone 3gs",        2009, 2011, "iPhone 3GS"),
    ("iphone 3g",         2008, 2010, "iPhone 3G"),
    ("iphone 4s",         2011, 2013, "iPhone 4S"),
    ("iphone 4",          2010, 2012, "iPhone 4"),
    ("iphone 5s",         2013, 2015, "iPhone 5S"),
    ("iphone 5c",         2013, 2015, "iPhone 5C"),
    ("iphone 5",          2012, 2014, "iPhone 5"),
    ("iphone 6 plus",     2014, 2016, "iPhone 6 Plus"),
    ("iphone 6s plus",    2015, 2017, "iPhone 6S Plus"),
    ("iphone 6s",         2015, 2017, "iPhone 6S"),
    ("iphone 6",          2014, 2016, "iPhone 6"),
    ("iphone se",         2016, 2020, "iPhone SE"),
    ("iphone 7 plus",     2016, 2018, "iPhone 7 Plus"),
    ("iphone 7",          2016, 2018, "iPhone 7"),
    ("iphone 8 plus",     2017, 2019, "iPhone 8 Plus"),
    ("iphone 8",          2017, 2019, "iPhone 8"),
    ("iphone xs max",     2018, 2020, "iPhone XS Max"),
    ("iphone xs",         2018, 2020, "iPhone XS"),
    ("iphone xr",         2018, 2020, "iPhone XR"),
    ("iphone x",          2017, 2019, "iPhone X"),
    ("iphone 11 pro max", 2019, 2021, "iPhone 11 Pro Max"),
    ("iphone 11 pro",     2019, 2021, "iPhone 11 Pro"),
    ("iphone 11",         2019, 2021, "iPhone 11"),
    ("iphone 12 pro max", 2020, 2022, "iPhone 12 Pro Max"),
    ("iphone 12 pro",     2020, 2022, "iPhone 12 Pro"),
    ("iphone 12 mini",    2020, 2022, "iPhone 12 Mini"),
    ("iphone 12",         2020, 2022, "iPhone 12"),
    ("iphone 13 pro max", 2021, 2023, "iPhone 13 Pro Max"),
    ("iphone 13 pro",     2021, 2023, "iPhone 13 Pro"),
    ("iphone 13 mini",    2021, 2023, "iPhone 13 Mini"),
    ("iphone 13",         2021, 2023, "iPhone 13"),
    ("iphone 14 pro max", 2022, 2024, "iPhone 14 Pro Max"),
    ("iphone 14 pro",     2022, 2024, "iPhone 14 Pro"),
    ("iphone 14",         2022, 2024, "iPhone 14"),
    ("iphone 15 pro max", 2023, 2026, "iPhone 15 Pro Max"),
    ("iphone 15 pro",     2023, 2026, "iPhone 15 Pro"),
    ("iphone 15",         2023, 2026, "iPhone 15"),
    ("iphone 16",         2024, 2027, "iPhone 16"),
    ("sm-g920",  2015, 2017, "Samsung S6"),
    ("sm-g930",  2016, 2018, "Samsung S7"),
    ("sm-g935",  2016, 2018, "Samsung S7 Edge"),
    ("sm-g950",  2017, 2019, "Samsung S8"),
    ("sm-g960",  2018, 2020, "Samsung S9"),
    ("sm-g970",  2019, 2021, "Samsung S10e"),
    ("sm-g973",  2019, 2021, "Samsung S10"),
    ("sm-g975",  2019, 2021, "Samsung S10+"),
    ("sm-g980",  2020, 2022, "Samsung S20"),
    ("sm-g991",  2021, 2023, "Samsung S21"),
    ("sm-s901",  2022, 2024, "Samsung S22"),
    ("sm-s911",  2023, 2025, "Samsung S23"),
    ("sm-s921",  2024, 2026, "Samsung S24"),
    ("galaxy s6", 2015, 2017, "Samsung Galaxy S6"),
    ("galaxy s7", 2016, 2018, "Samsung Galaxy S7"),
    ("galaxy s8", 2017, 2019, "Samsung Galaxy S8"),
    ("galaxy s9", 2018, 2020, "Samsung Galaxy S9"),
    ("galaxy s10",2019, 2021, "Samsung Galaxy S10"),
    ("galaxy s20",2020, 2022, "Samsung Galaxy S20"),
    ("galaxy s21",2021, 2023, "Samsung Galaxy S21"),
    ("galaxy s22",2022, 2024, "Samsung Galaxy S22"),
    ("galaxy s23",2023, 2025, "Samsung Galaxy S23"),
    ("galaxy s24",2024, 2026, "Samsung Galaxy S24"),
    ("pixel 2 xl",  2017, 2019, "Pixel 2 XL"),
    ("pixel 2",     2017, 2019, "Pixel 2"),
    ("pixel 3a",    2019, 2021, "Pixel 3a"),
    ("pixel 3 xl",  2018, 2020, "Pixel 3 XL"),
    ("pixel 3",     2018, 2020, "Pixel 3"),
    ("pixel 4 xl",  2019, 2021, "Pixel 4 XL"),
    ("pixel 4a",    2020, 2022, "Pixel 4a"),
    ("pixel 4",     2019, 2021, "Pixel 4"),
    ("pixel 5",     2020, 2022, "Pixel 5"),
    ("pixel 6 pro", 2021, 2023, "Pixel 6 Pro"),
    ("pixel 6",     2021, 2023, "Pixel 6"),
    ("pixel 7 pro", 2022, 2024, "Pixel 7 Pro"),
    ("pixel 7",     2022, 2024, "Pixel 7"),
    ("pixel 8 pro", 2023, 2025, "Pixel 8 Pro"),
    ("pixel 8",     2023, 2025, "Pixel 8"),
    ("pixel 9",     2024, 2026, "Pixel 9"),
    ("canon eos 5d mark iv",  2016, 2099, "Canon 5D Mk IV"),
    ("canon eos 5d mark iii", 2012, 2018, "Canon 5D Mk III"),
    ("canon eos 5d mark ii",  2008, 2014, "Canon 5D Mk II"),
    ("canon eos 6d mark ii",  2017, 2099, "Canon 6D Mk II"),
    ("canon eos 6d",          2012, 2018, "Canon 6D"),
    ("canon eos 90d",         2019, 2099, "Canon 90D"),
    ("canon eos 80d",         2016, 2021, "Canon 80D"),
    ("canon eos 70d",         2013, 2018, "Canon 70D"),
    ("canon eos r5",          2020, 2099, "Canon EOS R5"),
    ("canon eos r6",          2020, 2099, "Canon EOS R6"),
    ("canon eos r",           2018, 2099, "Canon EOS R"),
    ("nikon d850",  2017, 2099, "Nikon D850"),
    ("nikon d810",  2014, 2019, "Nikon D810"),
    ("nikon d800",  2012, 2017, "Nikon D800"),
    ("nikon d750",  2014, 2020, "Nikon D750"),
    ("nikon d7500", 2017, 2099, "Nikon D7500"),
    ("nikon d7200", 2015, 2019, "Nikon D7200"),
    ("nikon d3500", 2018, 2099, "Nikon D3500"),
    ("nikon z6",    2018, 2099, "Nikon Z6"),
    ("nikon z7",    2018, 2099, "Nikon Z7"),
    ("ilce-7m3",    2018, 2099, "Sony A7 III"),
    ("ilce-7m2",    2014, 2020, "Sony A7 II"),
    ("ilce-7rm4",   2019, 2099, "Sony A7R IV"),
    ("ilce-7rm3",   2017, 2099, "Sony A7R III"),
    ("ilce-6400",   2019, 2099, "Sony A6400"),
    ("ilce-6300",   2016, 2020, "Sony A6300"),
    ("gopro hero 12", 2023, 2099, "GoPro Hero 12"),
    ("gopro hero 11", 2022, 2099, "GoPro Hero 11"),
    ("gopro hero 10", 2021, 2099, "GoPro Hero 10"),
    ("gopro hero 9",  2020, 2099, "GoPro Hero 9"),
    ("gopro hero 8",  2019, 2099, "GoPro Hero 8"),
    ("gopro hero 7",  2018, 2099, "GoPro Hero 7"),
    ("gopro hero 6",  2017, 2099, "GoPro Hero 6"),
    ("dji",           2012, 2099, "DJI Camera"),
]
# Longest first, so "iphone 6s plus" is tried before "iphone 6s"
_DEVICE_DB.sort(key=lambda device: -len(device[0]))

# QT fingerprint DB: (first_16_luma_values, release_year, latest_year, label)
_QT_DB = [
    ((2,1,1,2,2,4,5,6,1,1,1,2,3,6,6,6),    1992, 2099, "IJG q95"),
    ((3,2,2,3,5,8,10,12,2,2,3,4,5,12,12,11),1992, 2099, "IJG q90"),
    ((4,3,3,4,5,8,10,12,3,3,4,5,7,12,12,11),1992, 2099, "IJG q85/WhatsApp"),
    ((6,4,4,6,10,16,20,24,5,5,6,8,13,24,22,18),1992,2099,"IJG q80"),
    ((8,6,6,8,12,20,26,31,6,6,7,10,17,29,28,22),1992,2099,"IJG q75"),
    ((16,11,10,16,24,40,51,61,12,12,14,19,26,58,60,55), 2010, 2013, "iPhone 4/iOS4-5"),
    ((2,2,2,2,3,4,5,6,2,2,2,2,3,4,5,6),    2014, 2016, "iPhone 6/iOS8-9"),
    ((2,2,2,2,3,3,4,5,2,2,2,2,3,3,4,5),    2016, 2019, "iPhone 7-8/iOS10-12"),
    ((1,1,1,1,2,2,3,3,1,1,1,1,2,2,3,3),    2019, 2099, "iPhone 11+/iOS13+"),
    ((4,3,3,4,6,10,13,16,3,3,3,4,6,10,13,16),2016,2018,"Samsung S7/S8"),
    ((3,2,2,3,5,8,10,12,2,2,2,3,5,8,10,12), 2018, 2021, "Samsung S9-S21"),
    ((2,1,1,2,2,3,3,4,1,1,1,2,2,3,3,4),    2018, 2099, "Google Pixel 3+"),
    ((1,1,1,1,1,2,2,2,1,1,1,1,1,2,2,2),    2005, 2099, "Canon EOS DSLR"),
    ((2,1,1,2,3,5,6,7,1,1,2,2,3,5,6,5),    2005, 2099, "Nikon DSLR"),
    ((3,2,2,3,5,8,10,12,2,2,3,4,5,12,12,11),2013,2099, "Sony mirrorless"),
]


class RecoverDate:
    """
    Forensic date recovery — finds the best available date for each file
    and renames it as MM-DD-YYYY_originalname.ext.
    Year-only confidence: 00-00-YYYY_originalname.ext
    """

    MIN_YEAR = 1990
    MAX_YEAR = datetime.now().year

    IMAGE_EXTS = {'.jpg','.jpeg','.tif','.tiff','.png','.heic','.heif',
                  '.webp','.cr2','.nef','.arw','.orf','.rw2','.dng','.raw'}
    VIDEO_EXTS = {'.mp4','.m4v','.mov','.3gp','.avi','.mkv','.webm','.wmv','.flv'}
    AUDIO_EXTS = {'.mp3','.m4a','.aac','.flac','.ogg','.opus','.wma','.wav','.aiff'}
    OFFICE_EXTS= {'.docx','.xlsx','.pptx','.odt','.ods','.odp'}

    def __init__(self):
        self.recovery_date: Optional[datetime] = None
        self.drive_year_min: int = self.MIN_YEAR
        self.drive_year_max: int = self.MAX_YEAR
        self.stats = {'renamed': 0, 'skipped': 0, 'failed': 0}

    # ── helpers ───────────────────────────────────────────────────────────────

    def _sane(self, dt: Optional[datetime]) -> Optional[datetime]:
        if dt and self.MIN_YEAR <= dt.year <= self.MAX_YEAR:
            return dt
        return None

    def _parse_dt(self, s: str) -> Optional[datetime]:
        for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
                    "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(s.strip()[:19], fmt)
            except (ValueError, AttributeError):
                pass
        try:
            return datetime.strptime(s.strip()[:16], "%Y-%m-%dT%H:%M")
        except (ValueError, AttributeError):
            return None

    def _lookup_device(self, make: str, model: str) -> Optional[Tuple[int, int, str]]:
        combined = (make + " " + model).lower()
        # Written "HERO12" and "Z 6" by the cameras themselves
        combined = re.sub(r'\bhero(\d)', r'hero \1', combined)
        combined = re.sub(r'\bz (\d)', r'z\1', combined)
        for needle, ry, ly, label in _DEVICE_DB:
            # "canon eos r" must not match "canon eos rebel"; Samsung codes do carry a region letter
            end = '' if needle.startswith('sm-') else r'(?![a-z0-9])'
            if re.search(re.escape(needle) + end, combined):
                return (ry, ly, label)
        return None

    def _extract_luma_qt(self, data: bytes) -> Optional[tuple]:
        i = 0
        while i < len(data) - 4:
            if data[i] != 0xFF:
                i += 1; continue
            marker = data[i+1]
            if marker == 0xD8: i += 2; continue
            if marker in (0xD9, 0xDA): break
            if i + 3 >= len(data): break
            length = struct.unpack_from(">H", data, i+2)[0]
            if marker == 0xDB:
                offset, end = i + 4, i + 2 + length
                while offset + 65 <= end:
                    qt_info = data[offset]
                    precision, table_id = qt_info >> 4, qt_info & 0x0F
                    if precision == 0:
                        if table_id == 0:
                            return tuple(data[offset+1: offset+65])
                        offset += 65
                    else:
                        if table_id == 0:
                            return tuple(struct.unpack_from(">64H", data, offset+1))
                        offset += 129
            i += 2 + length
        return None

    def _match_qt(self, qt: tuple) -> Optional[Tuple[int, int, str]]:
        if not qt or len(qt) < 16:
            return None
        fp = qt[:16]
        best, best_score = None, -1
        for db_fp, ry, ly, label in _QT_DB:
            score = sum(1 for a, b in zip(fp, db_fp) if a == b)
            if score > best_score:
                best_score, best = score, (ry, ly, label)
        return best if best and best_score >= 12 else None

    # ── individual strategies ─────────────────────────────────────────────────

    def _exif_dates(self, exif) -> Tuple[Optional[datetime], Optional[datetime]]:
        """Return (captured, last changed) from a PIL Exif object."""
        # DateTimeOriginal and DateTimeDigitized live in the Exif sub-directory, not the main one
        sub = exif.get_ifd(0x8769)
        captured = next(filter(None, (
            self._sane(self._parse_dt(str(value)))
            for value in (sub.get(0x9003), sub.get(0x9004), exif.get(0x9003), exif.get(0x9004)) if value
        )), None)
        return captured, self._sane(self._parse_dt(str(exif.get(0x0132, ''))))

    def _exif(self, path: Path) -> Tuple[Optional[datetime], Optional[datetime], str, str]:
        """Return (captured, last changed, make, model)."""
        try:
            with Image.open(path) as img:
                exif = img.getexif()
                make, model = (str(exif.get(tag) or '').strip('\0 ') for tag in (0x010F, 0x0110))
                return *self._exif_dates(exif), make, model
        except Exception:
            return None, None, '', ''

    def _thumbnail_exif(self, path: Path) -> Optional[datetime]:
        try:
            with Image.open(path) as img:
                exif_raw = img.info.get("exif", b"")
            thumb_start = exif_raw.find(b'\xff\xd8', 6)
            if thumb_start != -1:
                with Image.open(io.BytesIO(exif_raw[thumb_start:])) as thumb:
                    captured, changed = self._exif_dates(thumb.getexif())
                    return captured or changed
        except Exception:
            pass
        return None

    def _read_ends(self, path: Path, head: int, tail: int) -> bytes:
        """Read the start and end of a file, where metadata is normally stored."""
        with open(path, 'rb') as f:
            data = f.read(head)
            size = os.path.getsize(path)
            if size > head:
                f.seek(max(head, size - tail))
                data += f.read()
        return data

    def _xmp(self, path: Path) -> Optional[datetime]:
        try:
            data = self._read_ends(path, 1 << 20, 1 << 18)
        except OSError:
            return None
        start = data.find(b'<x:xmpmeta')
        if start == -1:
            start = data.find(b'<?xpacket begin')
        if start == -1:
            return None
        end = data.find(b'</x:xmpmeta>', start)
        block = data[start: end if end != -1 else start + (1 << 18)]
        # Values are written as <tag>value</tag> or as tag="value"
        for tag in (b'exif:DateTimeOriginal', b'photoshop:DateCreated', b'xmp:CreateDate', b'xmp:ModifyDate'):
            for m in re.finditer(tag + rb'(?:\s*=\s*["\']|>)\s*([^"\'<]{10,35})', block):
                dt = self._sane(self._parse_dt(m.group(1).decode(errors='ignore')))
                if dt:
                    return dt
        return None

    def _makernotes(self, path: Path) -> Optional[datetime]:
        _re = re.compile(
            rb'(\d{4})[:\-/](\d{2})[:\-/](\d{2})[T ](\d{2}):(\d{2}):(\d{2})'
        )
        try:
            with open(path, 'rb') as f:
                data = f.read(min(524288, os.path.getsize(path)))
            for m in _re.finditer(data):
                try:
                    dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                                  int(m.group(4)), int(m.group(5)), int(m.group(6)))
                    if self._sane(dt):
                        return dt
                except ValueError:
                    pass
        except Exception:
            pass
        return None

    def _filename(self, path: Path) -> Tuple[Optional[datetime], DatePrecision]:
        patterns = [
            (r'(?:IMG|VID|DSC|DCIM|PIC|MOV|PICT|photo)[_\-]?(\d{4})(\d{2})(\d{2})', 1, 2, 3),
            (r'(\d{4})[_\-](\d{2})[_\-](\d{2})', 1, 2, 3),
            (r'(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)',1, 2, 3),
            (r'[Ss]creenshot[_\- ](\d{4})[_\-](\d{2})[_\-](\d{2})', 1, 2, 3),
            (r'WhatsApp\s+\w+\s+(\d{4})-(\d{2})-(\d{2})', 1, 2, 3),
            (r'(?:^|[_\-\s(])(\d{4})(?:$|[_\-\s)])', 1, None, None),
        ]
        # PhotoRec names files f<sector number>, which can look like a date
        stem = re.sub(r'^[ft]\d{7,}(?=_|$)', '', path.stem)
        for pat, yi, mi, di in patterns:
            m = re.search(pat, stem)
            if not m:
                continue
            try:
                year  = int(m.group(yi))
                month = int(m.group(mi)) if mi else 1
                day   = int(m.group(di)) if di else 1
                if not (1 <= month <= 12 and 1 <= day <= 31):
                    continue
                dt = datetime(year, month, day)
                if not self._sane(dt):
                    continue
                if mi and di:
                    return dt, DatePrecision.FULL
                elif mi:
                    return dt, DatePrecision.MONTH
                else:
                    return dt, DatePrecision.YEAR
            except (ValueError, IndexError):
                pass
        return None, DatePrecision.UNKNOWN

    def _mp4_created(self, path: Path) -> Optional[datetime]:
        """Read the creation time from moov/mvhd, wherever moov is in the file."""
        with open(path, 'rb') as f:
            def boxes(pos: int, end: int):
                while pos + 8 <= end:
                    f.seek(pos)
                    head = f.read(16)
                    if len(head) < 8:
                        return
                    size, kind = struct.unpack_from('>I4s', head)
                    header = 8
                    if size == 1 and len(head) == 16:
                        size, header = struct.unpack_from('>Q', head, 8)[0], 16
                    elif size == 0:
                        size = end - pos
                    if size < header:
                        return
                    yield kind, pos + header, pos + size
                    pos += size

            for kind, start, end in boxes(0, os.path.getsize(path)):
                if kind != b'moov':
                    continue
                for child, start, _ in boxes(start, end):
                    if child == b'mvhd':
                        f.seek(start)
                        body = f.read(12)
                        secs = struct.unpack_from('>Q' if body[0] else '>I', body, 4)[0]
                        # The epoch is 1904, but some cameras count from 1970
                        for epoch in (datetime(1904, 1, 1), datetime(1970, 1, 1)):
                            dt = self._sane(epoch + timedelta(seconds=secs)) if secs else None
                            if dt:
                                return dt
        return None

    def _video_container(self, path: Path) -> Optional[datetime]:
        try:
            tags = ffprobe(path, 'format_tags').get('format', {}).get('tags', {})
            tags = {key.lower(): value for key, value in tags.items()}
        except Exception:
            tags = {}
        # Apple stores the local capture time here; mvhd and creation_time are in UTC
        dt = self._sane(self._parse_dt(tags.get('com.apple.quicktime.creationdate', '')))
        if dt:
            return dt
        try:
            ext = path.suffix.lower()
            if ext in ('.mp4', '.m4v', '.mov', '.3gp'):
                dt = self._mp4_created(path)
                if dt:
                    return dt
            elif ext == '.avi':
                data = self._read_ends(path, 2097152, 0)
                idx = data.find(b'IDIT')
                if idx != -1:
                    sz  = struct.unpack_from("<I", data, idx+4)[0]
                    raw = data[idx+8: idx+8+sz].decode(errors='ignore').strip('\x00\r\n ')
                    for fmt in ("%a %b %d %H:%M:%S %Y", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M:%S"):
                        try:
                            return self._sane(datetime.strptime(raw[:24], fmt))
                        except ValueError:
                            pass
        except Exception:
            pass
        for key in ('creation_time', 'date'):
            dt = self._sane(self._parse_dt(tags.get(key, '')))
            if dt:
                return dt
        return None

    def _audio_tag(self, path: Path) -> Optional[datetime]:
        meta = AudioMetadata(path)
        for key in ('date', 'originaldate'):
            raw = meta.get(key, '')[:10]
            for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m", "%Y"):
                try:
                    dt = self._sane(datetime.strptime(raw, fmt))
                except ValueError:
                    continue
                if dt:
                    return dt
        return None

    def _pdf(self, path: Path) -> Optional[datetime]:
        _re = re.compile(rb"D:(\d{4})(\d{2})(\d{2})")
        if HAS_PYMUPDF:
            try:
                doc = fitz.open(str(path))
                for key in ('creationDate', 'modDate'):
                    raw = doc.metadata.get(key, '')
                    if raw:
                        m = re.match(r"D:(\d{4})(\d{2})(\d{2})", raw.strip())
                        if m:
                            return self._sane(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))))
            except Exception:
                pass
        try:
            data = self._read_ends(path, 65536, 65536)
        except OSError:
            return None
        for prefix in (rb'/CreationDate\s*\(', rb'/ModDate\s*\(', b''):
            for m in re.finditer(prefix + _re.pattern, data):
                try:
                    dt = self._sane(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))))
                except ValueError:
                    continue
                if dt:
                    return dt
        return None

    def _office(self, path: Path) -> Optional[datetime]:
        _re = re.compile(r'(\d{4})-(\d{2})-(\d{2})')
        try:
            with zipfile.ZipFile(path) as z:
                # Office Open XML, or OpenDocument
                part = next((n for n in ('docProps/core.xml', 'meta.xml') if n in z.namelist()), None)
                if not part:
                    return None
                xml = z.read(part).decode(errors='ignore')
                for tag in ('dcterms:created', 'meta:creation-date', 'dcterms:modified', 'dc:date'):
                    m = re.search(rf'<{tag}[^>]*>([^<]+)<', xml)
                    if m:
                        dm = _re.search(m.group(1))
                        if dm:
                            return self._sane(datetime(int(dm.group(1)), int(dm.group(2)), int(dm.group(3))))
        except Exception:
            pass
        return None

    def _filesystem(self, path: Path) -> Optional[datetime]:
        try:
            stat = path.stat()
            candidates = [stat.st_mtime]
            if hasattr(stat, 'st_birthtime'):
                candidates.append(stat.st_birthtime)
            candidates.append(stat.st_ctime)
            for ts in candidates:
                if ts <= 0:
                    continue
                dt = datetime.fromtimestamp(ts)
                if not self._sane(dt):
                    continue
                if self.recovery_date is not None:
                    if dt.date() >= self.recovery_date.date() - timedelta(days=1):
                        continue   # poisoned — stamped during or after recovery
                return dt
        except Exception:
            pass
        return None

    # ── master resolver ───────────────────────────────────────────────────────

    def resolve(self, path: Path) -> DateResult:
        ext  = path.suffix.lower()
        make = model = ''
        changed = None

        # 1. EXIF DateTimeOriginal
        if ext in self.IMAGE_EXTS:
            dt, changed, make, model = self._exif(path)
            if dt:
                return DateResult(dt, DatePrecision.FULL, "EXIF DateTimeOriginal")

        # 2. Embedded thumbnail EXIF
        if ext in self.IMAGE_EXTS:
            dt = self._thumbnail_exif(path)
            if dt:
                return DateResult(dt, DatePrecision.FULL, "Thumbnail EXIF")

        # 3. XMP block
        if ext in self.IMAGE_EXTS | {'.pdf', '.ai', '.eps'}:
            dt = self._xmp(path)
            if dt:
                return DateResult(dt, DatePrecision.FULL, "XMP metadata")

        # 4. EXIF DateTime, then MakerNotes raw scan
        if changed:
            return DateResult(changed, DatePrecision.FULL, "EXIF DateTime")
        if ext in self.IMAGE_EXTS:
            dt = self._makernotes(path)
            if dt:
                return DateResult(dt, DatePrecision.FULL, "MakerNotes")

        # 5. Filename (save partial result)
        fname_dt, fname_prec = self._filename(path)
        if fname_dt and fname_prec == DatePrecision.FULL:
            return DateResult(fname_dt, DatePrecision.FULL, "Filename")

        # 6. Video container
        if ext in self.VIDEO_EXTS:
            dt = self._video_container(path)
            if dt:
                return DateResult(dt, DatePrecision.FULL, "Video container")

        # 7. Audio tags
        if ext in self.AUDIO_EXTS:
            dt = self._audio_tag(path)
            if dt:
                return DateResult(dt, DatePrecision.YEAR, "Audio tag")

        # 8. PDF
        if ext == '.pdf':
            dt = self._pdf(path)
            if dt:
                return DateResult(dt, DatePrecision.FULL, "PDF CreationDate")

        # 9. Office XML
        if ext in self.OFFICE_EXTS:
            dt = self._office(path)
            if dt:
                return DateResult(dt, DatePrecision.FULL, "Office XML")

        # 10 + 11. Device model / QT floor
        device_floor = self._lookup_device(make, model) if (make or model) else None

        qt_floor = None
        if ext in {'.jpg', '.jpeg'}:
            try:
                with open(path, 'rb') as f:
                    raw_bytes = f.read(min(65536, os.path.getsize(path)))
                qt = self._extract_luma_qt(raw_bytes)
                if qt:
                    qt_floor = self._match_qt(qt)
            except Exception:
                pass

        floor_low = floor_high = None
        floor_label = ""
        if device_floor:
            floor_low, floor_high, floor_label = device_floor
        if qt_floor:
            ql, qh, qlabel = qt_floor
            floor_low  = max(floor_low, ql)  if floor_low  is not None else ql
            floor_high = min(floor_high, qh) if floor_high is not None else qh
            floor_label += (f" + QT:{qlabel}" if floor_label else f"QT:{qlabel}")

        if floor_low is not None:
            floor_low  = max(floor_low,  self.drive_year_min)
            floor_high = min(floor_high, self.drive_year_max)
            if floor_low > floor_high:
                floor_low, floor_high = self.drive_year_min, self.drive_year_max

        # 12. Filesystem timestamp (cross-referenced against device floor)
        fs_dt = self._filesystem(path)
        if fs_dt:
            if floor_low is not None:
                if floor_low <= fs_dt.year <= floor_high:
                    return DateResult(fs_dt, DatePrecision.FULL,
                                      f"Filesystem (confirmed: {floor_label})")
                elif fs_dt.year < floor_low:
                    return DateResult(datetime(floor_low, 1, 1), DatePrecision.YEAR,
                                      f"Device floor: {floor_label} (FS impossible)")
                else:
                    return DateResult(fs_dt, DatePrecision.FULL,
                                      f"Filesystem (post-device: {floor_label})")
            return DateResult(fs_dt, DatePrecision.FULL, "Filesystem timestamp")

        # Floor without FS
        if floor_low is not None:
            if fname_dt and floor_low <= fname_dt.year <= floor_high:
                return DateResult(fname_dt, fname_prec,
                                  f"Filename (confirmed: {floor_label})")
            return DateResult(datetime(floor_low, 1, 1), DatePrecision.YEAR,
                              f"Device/QT floor: {floor_label} ({floor_low}-{floor_high})")

        # Filename partial
        if fname_dt:
            return DateResult(fname_dt, fname_prec, "Filename (partial)")

        # 13. Drive-era fallback
        return DateResult(datetime(self.drive_year_min, 1, 1), DatePrecision.YEAR,
                          f"Drive era fallback ({self.drive_year_min}-{self.drive_year_max})")

    # ── public entry point ────────────────────────────────────────────────────

    def run(self):
        directory = PathUtils.get_directory()

        # Recovery date
        print("\nRecovery date — when did you copy files off the dead drive?")
        print("Filesystem timestamps from then on are poisoned and will be skipped.")
        raw = input("Recovery date (YYYY-MM-DD, or blank to skip): ").strip()
        if raw:
            try:
                self.recovery_date = datetime.strptime(raw, "%Y-%m-%d")
                print(f"OK Timestamps from {self.recovery_date.date() - timedelta(days=1)} onwards ignored.")
            except ValueError:
                print("Invalid format, skipping recovery date filter.")

        # Drive era
        print("\nDrive era — approximately when were files originally made?")
        print("Used as last-resort fallback. Leave blank to keep open.")
        for attr, label, default in [
            ('drive_year_min', 'Earliest year', self.MIN_YEAR),
            ('drive_year_max', 'Latest year',   self.MAX_YEAR),
        ]:
            while True:
                raw = input(f"{label} (default {default}): ").strip()
                if not raw:
                    setattr(self, attr, default)
                    break
                if raw.isdigit() and self.MIN_YEAR <= int(raw) <= self.MAX_YEAR:
                    setattr(self, attr, int(raw))
                    break
                print(f"Enter a year between {self.MIN_YEAR} and {self.MAX_YEAR}.")
        if self.drive_year_min > self.drive_year_max:
            self.drive_year_min, self.drive_year_max = self.drive_year_max, self.drive_year_min

        recursive = UserInput.yes_no("Recursive?")

        # Collect files
        all_exts = (MediaExtensions.IMAGE | MediaExtensions.VIDEO | MediaExtensions.AUDIO |
                    self.IMAGE_EXTS | self.VIDEO_EXTS | self.AUDIO_EXTS | self.OFFICE_EXTS | {'.pdf'})
        files = FileScanner.scan(directory, all_exts, recursive)
        if not files:
            print("No media files found.")
            return

        # Preview
        print(f"\nFound {len(files)} file(s). Previewing first 5:\n")
        for path in files[:5]:
            result = self.resolve(path)
            print(f"  {path.name}")
            print(f"  -> {result.prefix()}_{path.name}  [{result.source}]\n")

        if not UserInput.yes_no(f"\nRename all {len(files)} files?"):
            return

        print()
        for path in files:
            try:
                # Files from an earlier run keep their date, even if it was year-only
                if re.match(r'^\d{2}-\d{2}-\d{4}_', path.name):
                    print(f"SKIP {path.name} (already dated)")
                    self.stats['skipped'] += 1
                    continue

                result = self.resolve(path)
                prefix = result.prefix()
                new_name = f"{prefix}_{path.name}"
                new_path = path.parent / new_name

                # Handle collision
                if new_path.exists():
                    stem, i = path.stem, 1
                    while new_path.exists():
                        new_name = f"{prefix}_{stem}_{i}{path.suffix}"
                        new_path = path.parent / new_name
                        i += 1

                path.rename(new_path)
                print(f"OK  {path.name}")
                print(f"    -> {new_name}  [{result.source}]")
                self.stats['renamed'] += 1

            except Exception as e:
                print(f"ERR {path.name}: {e}")
                self.stats['failed'] += 1

        print(f"\nRenamed: {self.stats['renamed']} | Skipped: {self.stats['skipped']} | Failed: {self.stats['failed']}")


# ============================================================================
# TOOL 21: IDENTIFY MUSIC
# ============================================================================

class InvalidKey(Exception):
    pass


class MusicIdentifier:
    """Fills in missing tags from acoustid.org, which recognises a track by its audio fingerprint."""
    URL = 'https://api.acoustid.org/v2/lookup'
    KEY_FILE = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'media-tools' / 'acoustid-key'
    MIN_SCORE = 0.8
    INTERVAL = 0.35  # The service allows three requests per second
    
    def __init__(self):
        self.key = os.environ.get('ACOUSTID_API_KEY', '').strip()
        if not self.key and self.KEY_FILE.is_file():
            self.key = self.KEY_FILE.read_text().strip()
        self.key_is_new = False
        self.last_request = 0.0
    
    def run(self, files: List[Path]):
        untagged = []
        for f in files:
            meta = AudioMetadata(f)
            if all(meta.get(field) for field in ('title', 'artist', 'album')):
                continue
            if f.suffix.lower() == '.aac':
                print(f"SKIP {f.name} (.aac files cannot hold tags)")
                continue
            untagged.append(f)
        print(f"{len(untagged)} of {len(files)} files lack a title, artist or album.")
        if not untagged:
            return
        
        print("Their fingerprints and lengths are sent to acoustid.org, not the audio or the file names.\n")
        if not self.key and not self._ask_key():
            return
        
        matches = {}
        for i, f in enumerate(untagged, 1):
            try:
                recording = self._identify(f)
            except InvalidKey:
                return
            except ConnectionError as e:
                print(f"ERR {e}")
                break
            except Exception as e:
                print(f"ERR {f.name}: {e}")
                continue
            if recording:
                matches[f] = recording
                print(f"OK  [{i}/{len(untagged)}] {f.name} -> {self._credit(recording)} - {recording['title']}")
            else:
                print(f"--  [{i}/{len(untagged)}] {f.name}: no match that fits its tags")
        
        changes = self._new_tags(matches, files)
        if not changes:
            print("\nNothing to add.")
            return
        print("\nMissing tags that would be added:")
        for f, tags in changes.items():
            print(f"  {f.name}: " + ", ".join(f"{field}={value}" for field, value in tags.items()))
        if not UserInput.yes_no(f"\nWrite them to {len(changes)} files? Existing tags are kept"):
            print("Cancelled")
            return
        
        ok, fail = 0, 0
        for f, tags in changes.items():
            try:
                self._write(f, tags)
                ok += 1
            except Exception as e:
                print(f"ERR {f.name}: {e}")
                fail += 1
        print(f"\nTagged: {ok} | Not identified: {len(untagged) - len(matches)} | Failed: {fail}")
    
    def _ask_key(self) -> bool:
        print("This needs a free AcoustID application key: https://acoustid.org/new-application")
        self.key = input("Key (Enter to cancel): ").strip()
        self.key_is_new = bool(self.key)
        return self.key_is_new
    
    def _save_key(self):
        self.key_is_new = False
        try:
            self.KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
            self.KEY_FILE.unlink(missing_ok=True)
            with open(os.open(self.KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as file:
                file.write(self.key + '\n')
            print(f"Key saved to {self.KEY_FILE}")
        except OSError as e:
            print(f"The key could not be saved: {e}")
    
    def _identify(self, f: Path) -> Optional[dict]:
        """The best matching recording that does not contradict the file's own title and artist."""
        r = subprocess.run(['fpcalc', '-json', str(f)], capture_output=True, text=True, errors='replace')
        try:
            info = json.loads(r.stdout)
        except ValueError:
            raise RuntimeError((r.stderr.strip().splitlines() or ["fpcalc failed"])[-1])
        
        while True:
            try:
                reply = self._request(info)
                break
            except InvalidKey:
                print("AcoustID does not accept this key.")
                if not self._ask_key():
                    raise
        if self.key_is_new:
            self._save_key()
        
        meta = AudioMetadata(f)
        title, artist = meta.get('title'), meta.get('artist')
        candidates = [(result['score'] * recording.get('sources', 1), recording)
                      for result in reply.get('results', []) if result['score'] >= self.MIN_SCORE
                      for recording in result.get('recordings', [])
                      if recording.get('title') and recording.get('artists')
                      and (not title or self._similar(title, recording['title']))
                      and (not artist or self._similar(artist, self._credit(recording)))]
        return max(candidates, key=lambda c: c[0])[1] if candidates else None
    
    def _request(self, info: dict) -> dict:
        body = urllib.parse.urlencode({
            'client': self.key, 'format': 'json', 'duration': int(info['duration']), 'fingerprint': info['fingerprint'],
            'meta': 'recordings releasegroups releases tracks sources'})
        request = urllib.request.Request(self.URL, gzip.compress(body.encode()),
                                         {'Content-Encoding': 'gzip', 'User-Agent': 'Media-Tools'})
        error = ''
        for attempt in range(3):
            time.sleep(max(0.0, self.last_request + self.INTERVAL * (1 + 10 * attempt) - time.monotonic()))
            self.last_request = time.monotonic()
            try:
                with urllib.request.urlopen(request, timeout=30) as r:
                    reply = json.load(r)
            except urllib.error.HTTPError as e:
                try:
                    reply = json.load(e)
                except ValueError:
                    reply = {'error': {'code': 5, 'message': f"HTTP {e.code}"}}
            except (OSError, ValueError) as e:
                error = str(getattr(e, 'reason', None) or e)
                continue
            if reply.get('status') == 'ok':
                return reply
            problem = reply.get('error', {})
            if problem.get('code') == 4:
                raise InvalidKey
            error = problem.get('message', 'unknown error')
            if problem.get('code') not in (5, 13, 14):  # Server trouble or too many requests
                raise RuntimeError(f"AcoustID: {error}")
        raise ConnectionError(f"acoustid.org is not available: {error}")
    
    @staticmethod
    def _credit(item: dict) -> str:
        artists = item.get('artists', [])
        return ''.join(a['name'] + (a.get('joinphrase', ', ') if i < len(artists) else '')
                       for i, a in enumerate(artists, 1))
    
    @staticmethod
    def _similar(a: str, b: str) -> bool:
        """Equal, or one contains the other ("Song" and "Song (Remastered)"), ignoring case, accents and punctuation."""
        a, b = (re.sub(r'[\W_]+', '', unicodedata.normalize('NFKD', t).casefold()) or t for t in (a, b))
        shorter, longer = sorted((a, b), key=len)
        return a == b or (len(shorter) >= 4 and shorter in longer)
    
    def _new_tags(self, matches: Dict[Path, dict], files: List[Path]) -> Dict[Path, dict]:
        albums = {f: self._albums(recording) for f, recording in matches.items()}
        identified = Counter(f.parent for f in matches)
        in_folder = Counter(f.parent for f in files)
        shared = Counter((f.parent, release) for f, found in albums.items() for release in {a['release'] for a in found})
        changes = {}
        for f, recording in matches.items():
            meta = AudioMetadata(f)
            tags = {'title': recording['title'], 'artist': self._credit(recording)}
            album = meta.get('album')
            found = [a for a in albums[f] if not album or self._similar(album, a['album'])]
            if found:
                def rank(a):
                    # A folder is usually one album, so prefer a release that holds most of its files
                    votes = shared[f.parent, a['release']]
                    votes = votes if votes >= 3 and votes * 2 >= identified[f.parent] else 0
                    return votes, a['kind'], -a['year'], -abs(a['tracks'] - in_folder[f.parent]), a['release']
                best = max(found, key=rank)
                tags.update({'album': best['album'], 'albumartist': best['artist'],
                             'date': str(best['year']) if best['year'] < 9999 else '',
                             'tracknumber': str(best['track']),
                             'discnumber': str(best['disc']) if best['discs'] > 1 else ''})
            tags = {field: value for field, value in tags.items() if value and not meta.get(field)}
            if tags:
                changes[f] = tags
        return changes
    
    @staticmethod
    def _albums(recording: dict) -> List[dict]:
        """Every release of a recording, with the track's place on it."""
        found = []
        for group in recording.get('releasegroups', []):
            releases = group.get('releases', [])
            year = min((r.get('date', {}).get('year', 9999) for r in releases), default=9999)
            kind = 0 if group.get('secondarytypes') else {'Album': 3, 'EP': 2, 'Single': 1}.get(group.get('type'), 0)
            for release in releases:
                for medium in release.get('mediums', []):
                    for track in medium.get('tracks', []):
                        found.append({
                            'release': release['id'], 'album': release.get('title') or group.get('title', ''),
                            'artist': MusicIdentifier._credit(group), 'kind': kind, 'year': year,
                            'track': track['position'], 'disc': medium.get('position', 1),
                            'discs': release.get('medium_count', 1), 'tracks': release.get('track_count', 0)})
        return found
    
    @staticmethod
    def _write(f: Path, tags: Dict[str, str]):
        audio = MutagenFile(f, easy=True)
        if audio is None:
            raise ValueError("unrecognised audio format")
        had_tags = audio.tags is not None
        if not had_tags:
            audio.add_tags()
        for field, value in tags.items():
            id3_name, ape_name = AudioMetadata.OTHER_KEYS[field][:2]
            if isinstance(audio.tags, ID3):
                audio.tags.add(Frames[id3_name](encoding=3, text=[value]))
            elif isinstance(audio.tags, APEv2):
                audio.tags[ape_name] = value
            else:
                audio[field] = value
        if isinstance(audio.tags, EasyID3):
            audio.save(v2_version=4 if had_tags and ID3(f).version[1] == 4 else 3)
        else:
            audio.save()


# ============================================================================
# TOOL 22: DETECT MONO AND STEREO MUSIC
# ============================================================================

# Two channels count as one sound if what sets them apart is at least 40 dB quieter than the rest
MONO_LIMIT = 1e-4


def _channel_type(filepath: Path) -> str:
    import numpy as np

    info = ffprobe(filepath, 'stream=channels,sample_rate:format=duration', '-select_streams', 'a:0')
    stream = next(iter(info.get('streams', [])), {})
    channels = int(stream.get('channels', 0))
    if channels == 0:
        raise RuntimeError("no audio found")
    if channels != 2:
        return "Mono" if channels == 1 else "More than 2 channels"

    samples_left = float(info.get('format', {}).get('duration', 'inf')) * int(stream['sample_rate'])
    power, second, main = np.zeros((2, 2)), None, None
    with tempfile.TemporaryFile() as log, subprocess.Popen(
            ['ffmpeg', '-nostdin', '-v', 'error', '-i', str(filepath), '-map', '0:a:0', '-f', 'f32le', '-'],
            stdout=subprocess.PIPE, stderr=log) as decoder:
        while chunk := decoder.stdout.read(1 << 20):
            samples = np.frombuffer(chunk, '<f4').reshape(-1, 2).astype(float)
            power += samples.T @ samples
            samples_left -= len(samples)
            # The smaller eigenvalue is 0 if the channels differ only in volume or polarity, or if one is silent
            second, main = np.linalg.eigvalsh(power)
            # Stop once the rest of the song, even at full volume, could not change the result
            if second > MONO_LIMIT * (main + 2 * max(samples_left, 0)):
                decoder.kill()
                return "Stereo"
        if decoder.wait() != 0 or main is None:
            log.seek(0)
            errors = log.read().decode(errors='replace').strip().splitlines()
            raise RuntimeError(errors[-1] if errors else "no audio could be decoded")
    return "Stereo" if second > MONO_LIMIT * main else "Mono sound in a stereo file"


def detect_mono_stereo(directory: Path):
    if not _is_installed("numpy"):
        print("Error: numpy not installed.")
        print("Install: pip install numpy --break-system-packages")
        return

    files = FileScanner.scan_audio(directory, True)
    if not files:
        print("No audio files found.")
        return

    groups = {"Stereo": [], "Mono": [], "Mono sound in a stereo file": [], "More than 2 channels": [], "Could not be read": []}
    pool = ThreadPoolExecutor(4)
    try:
        jobs = [pool.submit(_channel_type, f) for f in files]
        for i, (f, job) in enumerate(zip(files, jobs), 1):
            print(f"\rChecking {i}/{len(files)}...", end='', flush=True)
            # A name that is not valid UTF-8 cannot be printed as it is
            name = str(f.relative_to(directory)).encode(errors='replace').decode()
            try:
                groups[job.result()].append(name)
            except Exception as e:
                groups["Could not be read"].append(f"{name}: {e}")
    finally:
        pool.shutdown(cancel_futures=True)

    print(f"\r{'':40}\r", end='')
    for title, names in groups.items():
        if names:
            print(f"\033[1m{title} ({len(names)})\033[0m")
            print(*(f"  {name}" for name in names), sep='\n', end='\n\n')
    print(f"{len(files)} songs: " + ", ".join(f"{len(n)} {t[0].lower()}{t[1:]}" for t, n in groups.items() if n))


# ============================================================================
# MAIN MENU
# ============================================================================

def show_menu(cmds: List[str], sel: int):
    clear()
    print("\033[1m  Media Tools\033[0m")
    print("  -----------\n")
    # Leave out the blank lines when the menu would not fit the terminal
    end = "\n\n" if shutil.get_terminal_size().lines > 2 * len(cmds) + 3 else "\n"
    for i, cmd in enumerate(cmds):
        print(f"\033[1m> {cmd}\033[0m" if i == sel else f"  {cmd}", end=end)


def run_command(cmd: str):
    clear()
    try:
        _run_tool(cmd)
    except KeyboardInterrupt:
        print("\n\nOperation cancelled")
    except Exception as e:
        print(f"\nError: {e}")
    
    input("\nPress Enter to continue...")


def _run_tool(cmd: str):
    if cmd == "Convert Video to WebM":
        if not check_ffmpeg():
            print("Error: ffmpeg not found")
        else:
            p = PathUtils.get_valid_path("File or directory: ")
            quality = int(UserInput.number("Quality percentage (1-100): ", 1, 100))
            files = FileScanner.scan_video(p, False)
            if files:
                out = PathUtils.ensure_output_dir(p.parent if p.is_file() else p, "Converted")
                convert_to_webm(files, quality, out)
            else:
                print("No video files found.")

    elif cmd == "Change Audio Volume":
        if not check_ffmpeg():
            print("Error: ffmpeg not found")
        else:
            p = PathUtils.get_valid_path("File or directory: ")
            inc = UserInput.choice("Volume:", {'1': 'Reduce', '2': 'Increase'}) == '2'
            pct = UserInput.number("Percentage (1-100): ", 1, 100)
            files = FileScanner.scan_audio(p, False)
            if files:
                out = PathUtils.ensure_output_dir(p.parent if p.is_file() else p)
                adjust_volume(files, pct if inc else -pct, out)
            else:
                print("No audio files found.")
    
    elif cmd == "Compare Audio Spectrograms":
        f1 = PathUtils.get_valid_path("First audio file: ")
        f2 = PathUtils.get_valid_path("Second audio file: ")
        compare_audio_spectrograms(f1, f2)
    
    elif cmd == "Convert Audio to Opus":
        if not check_ffmpeg():
            print("Error: ffmpeg not found")
        else:
            d = PathUtils.get_directory()
            files = FileScanner.scan_audio(d, False)
            if files:
                lossless = UserInput.yes_no("Lossless source (FLAC/WAV)?")
                out = PathUtils.ensure_output_dir(d, "Converted")
                convert_opus(files, lossless, out)
            else:
                print("No audio files found.")
    
    elif cmd == "Extract Video Frames":
        if not check_ffmpeg():
            print("Error: ffmpeg not found")
        else:
            f = PathUtils.get_valid_path("Video file: ")
            if MediaExtensions.is_video(f):
                extract_frames(f)
            else:
                print("Error: not a recognised video file.")

    elif cmd == "Sort Album by Disc":
        d = PathUtils.get_directory()
        organize_by_disc(d)
    
    elif cmd == "Find HDR Videos":
        d = PathUtils.get_directory()
        rec = UserInput.yes_no("Recursive?")
        find_hdr_videos(d, rec)

    elif cmd == "Identify Music":
        if not shutil.which('fpcalc'):
            print("Error: fpcalc not found. It is part of Chromaprint (chromaprint or libchromaprint-tools).")
        else:
            p = PathUtils.get_valid_path("File or directory: ")
            files = FileScanner.scan_audio(p, p.is_dir() and UserInput.yes_no("Recursive?"))
            if files:
                MusicIdentifier().run(files)
            else:
                print("No audio files found.")

    elif cmd == "Split Album by CUE Sheet":
        if not check_ffmpeg():
            print("Error: ffmpeg not found")
        else:
            f = PathUtils.get_valid_path("Lossless album file (.flac/.wav/.ape): ")
            split_lossless_album(f)
    
    elif cmd == "Crop Image Borders":
        d = PathUtils.get_directory()
        files = FileScanner.scan_image(d, False)
        if files:
            out = PathUtils.ensure_output_dir(d)
            crop_images(files, out)
        else:
            print("No image files found.")
    
    elif cmd == "Add Cover Art":
        d = PathUtils.get_directory("Audio directory: ")
        files = FileScanner.scan_audio(d, False)
        if files:
            thumb = PathUtils.get_valid_path("Thumbnail image: ")
            if MediaExtensions.is_image(thumb):
                add_thumbnails(files, thumb)
            else:
                print("Error: not a recognised image file.")
        else:
            print("No audio files found.")
    
    elif cmd == "Rename Files by Original Date":
        RecoverDate().run()

    elif cmd == "Remove Audio from Videos":
        if not check_ffmpeg():
            print("Error: ffmpeg not found")
        else:
            d = PathUtils.get_directory()
            files = FileScanner.scan_video(d, False)
            if files:
                out = PathUtils.ensure_output_dir(d)
                remove_video_audio(files, out)
            else:
                print("No video files found.")
    
    elif cmd == "Remove Metadata":
        d = PathUtils.get_directory()
        if UserInput.yes_no("WARNING: Modifies in-place. Continue?"):
            rec = UserInput.yes_no("Recursive?")
            imgs = FileScanner.scan_image(d, rec)
            vids = FileScanner.scan_video(d, rec)
            if vids and not check_ffmpeg():
                print("Error: ffmpeg not found, videos are skipped")
                vids = []
            if imgs or vids:
                remove_metadata(imgs + vids)
            else:
                print("No image or video files found.")
    
    elif cmd == "Rotate Videos":
        if not check_ffmpeg():
            print("Error: ffmpeg not found")
        else:
            d = PathUtils.get_directory()
            files = FileScanner.scan_video(d, False)
            if files:
                mode = UserInput.choice("Transform:", {
                    '1': '90°  clockwise',
                    '2': '180° flip',
                    '3': '270° clockwise',
                    '4': 'Mirror (horizontal)',
                })
                out = PathUtils.ensure_output_dir(d, "Rotated")
                rotate_videos(files, mode, out)
            else:
                print("No video files found.")
    
    elif cmd == "Detect Mono and Stereo Music":
        if not check_ffmpeg():
            print("Error: ffmpeg not found")
        else:
            detect_mono_stereo(PathUtils.get_directory())

    elif cmd == "Detect Playback Sample Rate":
        monitor_sample_rate()
    
    elif cmd == "Resize Image":
        f = PathUtils.get_valid_path("Image file: ")
        if MediaExtensions.is_image(f):
            with Image.open(f) as img:
                size = ImageOps.exif_transpose(img).size
                print(f"Original: {size[0]} x {size[1]}")
            mode = UserInput.choice("Mode:", {'1': 'Fit', '2': 'Fill', '3': 'Stretch'})
            mode = {'1': 'fit', '2': 'fill', '3': 'stretch'}[mode]
            if mode == 'fit':
                ws = input("Width (Enter to skip): ").strip()
                hs = input("Height (Enter to skip): ").strip()
                w = int(ws) if ws else None
                h = int(hs) if hs else None
            else:
                w = int(UserInput.number("Width: ", 1))
                h = int(UserInput.number("Height: ", 1))
            out_dir = PathUtils.ensure_output_dir(f.parent, "Scaled")
            out = out_dir / f"{f.stem}_scaled{f.suffix}"
            sz = scale_image(f, out, w, h, mode)
            print(f"Scaled to {sz[0]}x{sz[1]}")
            print(f"Saved: {out}")
        else:
            print("Error: not a recognised image file.")
    
    elif cmd == "Sort Music by Album":
        d = PathUtils.get_directory()
        MusicOrganizer(d).by_album()
    
    elif cmd == "Sort Music by Artist":
        d = PathUtils.get_directory()
        rec = UserInput.yes_no("Recursive?")
        MusicOrganizer(d).by_artist(rec)
    
    elif cmd == "Sort Music by Genre":
        d = PathUtils.get_directory()
        MusicOrganizer(d).by_genre()
    
    elif cmd == "Sort Media by Resolution":
        d = PathUtils.get_directory()
        organize_by_resolution(d)
    
    elif cmd == "View Metadata":
        p = PathUtils.get_valid_path("File or directory: ")
        if p.is_file():
            view_metadata(p)
        else:
            files = FileScanner.scan(p, MediaExtensions.AUDIO | MediaExtensions.VIDEO | MediaExtensions.IMAGE)
            for f in files[:10]:  # Limit to first 10
                view_metadata(f)
            if len(files) > 10:
                print(f"\n... and {len(files)-10} more files")
    
    elif cmd == "Quit":
        clear()
        print("\n\033[1mExiting\033[0m")
        sys.exit(0)


def main():
    if not sys.stdin.isatty():
        sys.exit("Error: Media Tools needs an interactive terminal")
    
    cmds = [
        "Add Cover Art",
        "Change Audio Volume",
        "Compare Audio Spectrograms",
        "Convert Audio to Opus",
        "Convert Video to WebM",
        "Crop Image Borders",
        "Detect Mono and Stereo Music",
        "Detect Playback Sample Rate",
        "Extract Video Frames",
        "Find HDR Videos",
        "Identify Music",
        "Remove Audio from Videos",
        "Remove Metadata",
        "Rename Files by Original Date",
        "Resize Image",
        "Rotate Videos",
        "Sort Album by Disc",
        "Sort Media by Resolution",
        "Sort Music by Album",
        "Sort Music by Artist",
        "Sort Music by Genre",
        "Split Album by CUE Sheet",
        "View Metadata",
        "Quit"
    ]
    
    sel = 0
    while True:
        show_menu(cmds, sel)
        key = get_key()
        if key == 'UP':
            sel = (sel - 1) % len(cmds)
        elif key == 'DOWN':
            sel = (sel + 1) % len(cmds)
        elif key == 'ENTER':
            run_command(cmds[sel])
        elif key == 'CTRL_C':
            clear()
            print("\n\033[1mExiting\033[0m")
            break


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        clear()
        print("\n\033[1mExiting\033[0m")

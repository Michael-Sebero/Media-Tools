<p align="center">
	<img src="https://i.postimg.cc/Hns6LNCz/document-tools.png" />

## How to Install

```
pip install pillow mutagen matplotlib librosa

git clone https://github.com/Michael-Sebero/Media-Tools

python3 /home/$USER/Media-Tools/media-tools.py
```

> **Requires `ffmpeg` and `ffprobe`** to be installed and available in `PATH` for most tools.

## Add Cover Art
This adds an image of the user's choice as the cover of `.mp3`, `.flac`, `.m4a`, `.ogg` and `.opus` files in a given directory.

## Change Audio Volume
This raises or lowers the volume of audio files in a given directory by a percentage and saves them to a separate folder.

## Compare Audio Spectrograms
This compares two audio files using a spectrogram during the first 8 minutes or less.

<p align="left">
    <img src="https://i.postimg.cc/4dgNCq02/comparison.png" style="width:50%; height:auto;" />
</p>

## Convert Audio to Opus
This converts all audio files in a given directory to `.opus` in a separate folder.

## Convert Video to WebM
This converts video files in a given directory to `.webm` (VP9/Opus) in a separate folder with adjustable quality.

## Crop Image Borders
This crops the single-coloured borders of images in a given directory and saves the results to an output folder.

## Detect Mono and Stereo Music
This recursively scans a directory for music and lists each song as stereo or mono. Stereo files are decoded to check their sound: a song is listed separately as mono sound in a stereo file if both channels carry the same recording or one of them is silent. Files are not changed.

## Detect Playback Sample Rate
This detects the sample rate of audio which is playing.

## Extract Video Frames
This extracts every frame from a video file as `.png` images into a `<video name>_frames` folder.

## Find HDR Videos
This recursively scans a directory for HDR video files and reports their HDR type (HDR10, Dolby Vision, HLG, HDR10+).

## Identify Music
This recognises songs by their sound and fills in a missing title, artist, album, album artist, date, track and disc number. It lists the tags it found and asks before writing them; existing tags are never changed. Genres are not filled in.

Requires `fpcalc` (Chromaprint), an internet connection and a free [AcoustID application key](https://acoustid.org/new-application), which is asked for once and stored in `~/.config/media-tools/acoustid-key`. The audio fingerprint and length of each untagged song are sent to acoustid.org, not the audio or the filename.

## Remove Audio from Videos
This removes audio from video files in a given directory.

## Remove Metadata
This removes metadata from image and video files in a given directory without re-encoding them.

## Rename Files by Original Date
This finds the date a file was made and puts it in front of the filename as `MM-DD-YYYY_`.

## Resize Image
This scales an image to any given dimension.

## Rotate Videos
This rotates a video by 90, 180 or 270 degrees depending on the user's choice.

## Sort Album by Disc
This sorts the songs of an album into one folder per disc, using their disc number tag.

## Sort Media by Resolution
This organizes media based off their resolution.

## Sort Music by Album
This organizes songs within a specified directory by creating folders named after their album metadata.

## Sort Music by Artist
This organizes songs within a specified directory by creating folders named after their artist and album metadata.

## Sort Music by Genre
This organizes songs by their genre, artist and albums associated with the artist.

## Split Album by CUE Sheet
This splits a `.flac`, `.wav` or `.ape` album into tagged tracks using its `.cue` file. `.ape` albums become `.flac`.

## View Metadata
This displays metadata associated with media files.

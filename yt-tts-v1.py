import tkinter as tk
from tkinter import ttk, messagebox
import threading
import queue
import time
import re
import subprocess
import base64
import json
import tempfile
import os
import winsound

from urllib.parse import urlparse, parse_qs


APP_TITLE = "YouTube Chat TTS for OBS"

messages = queue.Queue(maxsize=1)
stop_event = threading.Event()

browser_thread = None
speaker_thread = None

last_message_key = None

windows_voices = []
voice_id_by_label = {}


# --------------------------------------------------
# GUI UPDATES
# --------------------------------------------------

def update_status(text):
    try:
        root.after(0, lambda: status_var.set(text))
    except Exception:
        pass


def update_buttons(running):
    def apply():
        start_btn.config(state="disabled" if running else "normal")
        stop_btn.config(state="normal" if running else "disabled")

    try:
        root.after(0, apply)
    except Exception:
        pass


# --------------------------------------------------
# TEXT CLEANING
# --------------------------------------------------

def clean_text(text):
    return re.sub(r"\s+", " ", text).strip()


# --------------------------------------------------
# YOUTUBE URL CONVERTER
# --------------------------------------------------

def normalize_youtube_url(url):

    url = url.strip()

    if not url:
        raise ValueError("Please paste a YouTube link.")

    if not url.startswith(("https://", "http://")):
        url = "https://" + url

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()

    allowed_hosts = {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com"
    }

    if host not in allowed_hosts:
        raise ValueError("This does not appear to be a valid YouTube link.")

    video_id = None

    path_parts = [part for part in parsed.path.split("/") if part]
    query = parse_qs(parsed.query)

    if host in ("youtu.be", "www.youtu.be"):
        if path_parts:
            video_id = path_parts[0]

    else:
        if parsed.path in ("/watch", "/live_chat"):
            video_id = query.get("v", [None])[0]

        elif (
            len(path_parts) >= 2
            and path_parts[0] in ("live", "shorts", "embed", "v")
        ):
            video_id = path_parts[1]

    if not video_id or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError(
            "Could not find a valid YouTube video ID.\n\n"
            "Please paste a YouTube video or livestream URL."
        )

    return (
        "https://www.youtube.com/live_chat"
        f"?v={video_id}&is_popout=1"
    )


# --------------------------------------------------
# POWERSHELL HELPER
# --------------------------------------------------

def run_powershell(script, timeout=60):

    encoded = base64.b64encode(
        script.encode("utf-16le")
    ).decode("ascii")

    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )

    if result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip()
            or result.stdout.strip()
            or "PowerShell speech operation failed."
        )

    return result.stdout.strip()


# --------------------------------------------------
# WINDOWS ONECORE VOICE DETECTION
# --------------------------------------------------

def get_windows_speech_voices():

    script = r"""
$ErrorActionPreference = 'Stop'

Add-Type -AssemblyName System.Runtime.WindowsRuntime

[Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType=WindowsRuntime] | Out-Null

$items = @(
    [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices |
    ForEach-Object {
        [PSCustomObject]@{
            Name = $_.DisplayName
            Id = $_.Id
            Language = $_.Language
        }
    }
)

ConvertTo-Json -InputObject $items -Compress
"""

    output = run_powershell(script, timeout=30)

    if not output:
        return []

    data = json.loads(output)

    if isinstance(data, dict):
        data = [data]

    voices = []

    for item in data:

        name = str(item.get("Name", "")).strip()
        voice_id = str(item.get("Id", "")).strip()
        language = str(item.get("Language", "")).strip()

        if name and voice_id:

            label = f"{name} ({language})" if language else name

            voices.append({
                "label": label,
                "name": name,
                "id": voice_id,
                "language": language
            })

    return voices


# --------------------------------------------------
# WINDOWS ONECORE SPEECH SYNTHESIS
# --------------------------------------------------

def synthesize_with_windows_voice(text, voice_id, speaking_rate):

    text_b64 = base64.b64encode(
        text.encode("utf-8")
    ).decode("ascii")

    voice_id_b64 = base64.b64encode(
        (voice_id or "").encode("utf-8")
    ).decode("ascii")

    output_file = tempfile.NamedTemporaryFile(
        prefix="youtube_chat_tts_",
        suffix=".wav",
        delete=False
    )

    wav_path = output_file.name
    output_file.close()

    path_b64 = base64.b64encode(
        wav_path.encode("utf-8")
    ).decode("ascii")

    script = f"""
$ErrorActionPreference = 'Stop'

Add-Type -AssemblyName System.Runtime.WindowsRuntime

[Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType=WindowsRuntime] | Out-Null

[Windows.Storage.Streams.DataReader, Windows.Storage, ContentType=WindowsRuntime] | Out-Null

function Wait-WinRT($operation, [Type]$resultType) {{

    $method = [System.WindowsRuntimeSystemExtensions].GetMethods() |
        Where-Object {{
            $_.Name -eq 'AsTask' -and
            $_.IsGenericMethod -and
            $_.GetParameters().Count -eq 1 -and
            $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
        }} |
        Select-Object -First 1

    if (-not $method) {{
        throw 'Could not initialize the Windows speech operation.'
    }}

    $task = $method.MakeGenericMethod($resultType).Invoke(
        $null,
        @($operation)
    )

    $task.Wait()

    return $task.Result
}}

$text = [System.Text.Encoding]::UTF8.GetString(
    [System.Convert]::FromBase64String('{text_b64}')
)

$voiceId = [System.Text.Encoding]::UTF8.GetString(
    [System.Convert]::FromBase64String('{voice_id_b64}')
)

$wavPath = [System.Text.Encoding]::UTF8.GetString(
    [System.Convert]::FromBase64String('{path_b64}')
)

$synth = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer

try {{

    if ($voiceId) {{

        $selectedVoice = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices |
            Where-Object {{ $_.Id -eq $voiceId }} |
            Select-Object -First 1

        if (-not $selectedVoice) {{
            throw 'The selected Windows voice is no longer available.'
        }}

        $synth.Voice = $selectedVoice
    }}

    $synth.Options.SpeakingRate = {speaking_rate:.3f}

    $operation = $synth.SynthesizeTextToStreamAsync($text)

    $stream = Wait-WinRT `
        $operation `
        ([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])

    try {{

        $reader = [Windows.Storage.Streams.DataReader]::new(
            $stream.GetInputStreamAt(0)
        )

        try {{

            $size = [uint32]$stream.Size

            $null = Wait-WinRT `
                ($reader.LoadAsync($size)) `
                ([uint32])

            $bytes = [byte[]]::new([int]$size)

            $reader.ReadBytes($bytes)

            [System.IO.File]::WriteAllBytes(
                $wavPath,
                $bytes
            )
        }}
        finally {{
            $reader.Dispose()
        }}
    }}
    finally {{
        $stream.Dispose()
    }}
}}
finally {{
    $synth.Dispose()
}}
"""

    try:

        run_powershell(script, timeout=180)

        if stop_event.is_set():
            return

        winsound.PlaySound(
            wav_path,
            winsound.SND_FILENAME
        )

    finally:

        try:
            os.remove(wav_path)
        except OSError:
            pass


# --------------------------------------------------
# SPEECH WORKER
# --------------------------------------------------

def speak_worker():

    while not stop_event.is_set():

        try:
            text = messages.get(timeout=0.25)

        except queue.Empty:
            continue

        try:

            if not text or stop_event.is_set():
                continue

            update_status("Speaking: " + text[:70])

            selected_label = voice_var.get()

            voice_id = voice_id_by_label.get(
                selected_label,
                ""
            )

            speed = int(rate_var.get())

            speaking_rate = max(
                0.5,
                min(2.0, speed / 175.0)
            )

            synthesize_with_windows_voice(
                text,
                voice_id,
                speaking_rate
            )

        except Exception as e:

            update_status("TTS error: " + str(e))

        finally:

            messages.task_done()

    update_status("Speech worker stopped.")


# --------------------------------------------------
# YOUTUBE CHAT READER
# --------------------------------------------------

def chat_worker(url, include_username, interval):

    global last_message_key

    try:

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:

            browser = p.chromium.launch(headless=False)
            page = browser.new_page()

            update_status("Opening YouTube live chat...")

            page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=60000
            )

            update_status("Waiting for chat to load...")

            page.wait_for_selector(
                "yt-live-chat-text-message-renderer",
                timeout=60000
            )

            page.wait_for_timeout(3000)

            locator = page.locator(
                "yt-live-chat-text-message-renderer"
            )

            # Ignore messages already present at startup.
            count = locator.count()

            if count > 0:

                item = locator.nth(count - 1)

                author = clean_text(
                    item.locator("#author-name").inner_text()
                )

                body = clean_text(
                    item.locator("#message").inner_text()
                )

                last_message_key = (author, body)

            update_status(
                f"Chat connected. Delay: {interval} seconds. Waiting for messages..."
            )

            while not stop_event.is_set():

                try:

                    locator = page.locator(
                        "yt-live-chat-text-message-renderer"
                    )

                    count = locator.count()

                    if count == 0:
                        time.sleep(0.5)
                        continue

                    item = locator.nth(count - 1)

                    author = clean_text(
                        item.locator("#author-name").inner_text(timeout=3000)
                    )

                    body = clean_text(
                        item.locator("#message").inner_text(timeout=3000)
                    )

                    key = (author, body)

                    if body and key != last_message_key:

                        last_message_key = key

                        if include_username:
                            spoken_text = f"{author} says: {body}"
                        else:
                            spoken_text = body

                        update_status("New message from " + author)

                        messages.put(spoken_text)

                        # Wait until speech playback finishes.
                        messages.join()

                        if stop_event.is_set():
                            break

                        # Wait the selected delay after speech finishes.
                        time.sleep(interval)

                    else:
                        time.sleep(0.25)

                except Exception as e:

                    if stop_event.is_set():
                        break

                    update_status(
                        "Chat monitoring error: " + str(e)
                    )

                    time.sleep(1)

            browser.close()

    except Exception as e:

        update_status("Chat reader error: " + str(e))

    finally:

        update_buttons(False)


# --------------------------------------------------
# START
# --------------------------------------------------

def start():

    global browser_thread
    global speaker_thread
    global last_message_key
    global messages

    original_url = url_var.get().strip()

    try:
        chat_url = normalize_youtube_url(original_url)

    except ValueError as e:

        messagebox.showerror(
            "Invalid YouTube Link",
            str(e)
        )

        return

    if browser_thread and browser_thread.is_alive():
        return

    try:
        interval = max(1, min(30, int(interval_var.get())))
    except (ValueError, tk.TclError):

        messagebox.showerror(
            "Invalid Delay",
            "Please enter a delay between 1 and 30 seconds."
        )

        return

    stop_event.clear()

    messages = queue.Queue(maxsize=1)

    last_message_key = None

    update_buttons(True)

    video_id = parse_qs(
        urlparse(chat_url).query
    ).get("v", [""])[0]

    update_status(
        f"Opening chat for video: {video_id}"
    )

    include_username = include_username_var.get()

    speaker_thread = threading.Thread(
        target=speak_worker,
        daemon=True
    )

    browser_thread = threading.Thread(
        target=chat_worker,
        args=(
            chat_url,
            include_username,
            interval
        ),
        daemon=True
    )

    speaker_thread.start()
    browser_thread.start()


# --------------------------------------------------
# STOP
# --------------------------------------------------

def stop():

    stop_event.set()

    update_status("Stopping... Please wait.")

    stop_btn.config(state="disabled")


# --------------------------------------------------
# VOICE LIST
# --------------------------------------------------

def load_voices():

    global windows_voices
    global voice_id_by_label

    windows_voices = []
    voice_id_by_label = {}

    try:

        windows_voices = get_windows_speech_voices()

        labels = ["(Windows default)"]

        voice_id_by_label["(Windows default)"] = ""

        for voice in windows_voices:

            label = voice["label"]

            if label in voice_id_by_label:
                label = f'{label} [{voice["id"]}]'

            labels.append(label)

            voice_id_by_label[label] = voice["id"]

        voice_box["values"] = labels

        andika_label = next(
            (
                label
                for label in labels
                if "andika" in label.lower()
            ),
            "(Windows default)"
        )

        voice_var.set(andika_label)

        if andika_label == "(Windows default)":

            update_status(
                f"Loaded {len(windows_voices)} Windows voices. "
                "Andika was not found in the Windows speech voice list."
            )

        else:

            update_status(
                f"Loaded {len(windows_voices)} Windows voices. "
                "Microsoft Andika is ready."
            )

    except Exception as e:

        voice_box["values"] = ["(Windows default)"]

        voice_var.set("(Windows default)")

        voice_id_by_label = {
            "(Windows default)": ""
        }

        update_status("Could not load Windows voices: " + str(e))


# --------------------------------------------------
# CLOSE APPLICATION
# --------------------------------------------------

def close_app():

    stop_event.set()
    root.destroy()


# --------------------------------------------------
# USER INTERFACE
# --------------------------------------------------

root = tk.Tk()

root.title(APP_TITLE)
root.geometry("620x480")
root.resizable(False, False)


url_var = tk.StringVar()

rate_var = tk.IntVar(value=175)

voice_var = tk.StringVar(value="(Windows default)")

include_username_var = tk.BooleanVar(value=True)

interval_var = tk.IntVar(value=3)

status_var = tk.StringVar(
    value="Paste any YouTube video or livestream link."
)


frame = ttk.Frame(root, padding=16)

frame.pack(fill="both", expand=True)


# --------------------------------------------------
# YOUTUBE URL INPUT
# --------------------------------------------------

ttk.Label(
    frame,
    text="YouTube Video or Livestream URL"
).pack(anchor="w")

ttk.Label(
    frame,
    text=(
        "Paste any YouTube link. "
        "The app will find the live chat automatically."
    ),
    foreground="gray"
).pack(anchor="w", pady=(2, 5))

url_entry = ttk.Entry(
    frame,
    textvariable=url_var,
    width=84
)

url_entry.pack(fill="x", pady=(0, 12))


# --------------------------------------------------
# VOICE SELECTOR
# --------------------------------------------------

ttk.Label(
    frame,
    text="Windows Voice (Andika is selected automatically when available)"
).pack(anchor="w")

voice_box = ttk.Combobox(
    frame,
    textvariable=voice_var,
    state="readonly",
    width=60
)

voice_box.pack(anchor="w", pady=(4, 8))


# --------------------------------------------------
# USERNAME READING CHECKBOX
# --------------------------------------------------

ttk.Checkbutton(
    frame,
    text="Read usernames before messages",
    variable=include_username_var
).pack(anchor="w", pady=(0, 12))


# --------------------------------------------------
# CHAT READING INTERVAL
# --------------------------------------------------

ttk.Label(
    frame,
    text="Delay Between Chat Messages (seconds)"
).pack(anchor="w")

interval_box = ttk.Spinbox(
    frame,
    from_=1,
    to=30,
    textvariable=interval_var,
    width=8
)

interval_box.pack(anchor="w", pady=(4, 12))


# --------------------------------------------------
# SPEECH SPEED
# --------------------------------------------------

ttk.Label(
    frame,
    text="Speech Speed"
).pack(anchor="w")

ttk.Scale(
    frame,
    from_=100,
    to=250,
    variable=rate_var,
    orient="horizontal",
    length=360
).pack(anchor="w")


# --------------------------------------------------
# START AND STOP BUTTONS
# --------------------------------------------------

buttons = ttk.Frame(frame)

buttons.pack(anchor="w", pady=18)

start_btn = ttk.Button(
    buttons,
    text="Start Reading Chat",
    command=start
)

start_btn.pack(side="left", padx=(0, 8))

stop_btn = ttk.Button(
    buttons,
    text="Stop",
    command=stop,
    state="disabled"
)

stop_btn.pack(side="left")


ttk.Separator(frame).pack(fill="x", pady=8)


# --------------------------------------------------
# STATUS
# --------------------------------------------------

ttk.Label(
    frame,
    textvariable=status_var,
    wraplength=570
).pack(anchor="w")


# --------------------------------------------------
# OBS INSTRUCTIONS
# --------------------------------------------------

ttk.Label(
    frame,
    text=(
        "OBS: Capture Desktop Audio or add an "
        "Audio Output Capture source to hear the speech."
    ),
    wraplength=570
).pack(anchor="w", pady=(10, 0))


# --------------------------------------------------
# APPLICATION INFORMATION
# --------------------------------------------------

ttk.Label(
    frame,
    text=(
        "The livestream must be active and have "
        "public live chat enabled."
    ),
    foreground="gray",
    wraplength=570
).pack(anchor="w", pady=(6, 0))


# --------------------------------------------------
# INITIALIZE VOICES
# --------------------------------------------------

load_voices()


# --------------------------------------------------
# WINDOW CLOSE HANDLER
# --------------------------------------------------

root.protocol("WM_DELETE_WINDOW", close_app)

root.mainloop()
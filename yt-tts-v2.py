
import tkinter as tk
from tkinter import ttk, messagebox
import threading
import multiprocessing as mp
import queue
import time
import re
import subprocess
import base64
import json
import tempfile
import os
import winsound

from collections import deque
from urllib.parse import urlparse, parse_qs


APP_TITLE = "YouTube Chat TTS for OBS"
MAX_LOG_LINES = 500

# ==================================================
# SHARED APPLICATION STATE
# ==================================================

ui_queue = queue.Queue()
speech_queue = queue.Queue(maxsize=1)

speech_stop_event = threading.Event()

chat_process = None
chat_mp_queue = None
chat_mp_stop = None

speaker_thread = None
chat_running = False

windows_voices = []
voice_id_by_label = {}

root = None


# ==================================================
# YOUTUBE CHAT WORKER
# Runs in a separate process.
# Automatically reconnects after disconnection.
# ==================================================

def youtube_chat_process(video_id, output_queue, stop_flag):

    import pytchat

    chat = None

    retry_count = 0

    RETRY_BASE_DELAY = 5
    RETRY_MAX_DELAY = 60
    STABLE_CONNECTION_TIME = 60

    MAX_SEEN_MESSAGES = 2000

    seen_ids = set()
    seen_order = deque()

    first_connection = True

    def remember_message(message_id):

        if not message_id:
            return True

        if message_id in seen_ids:
            return False

        if len(seen_order) >= MAX_SEEN_MESSAGES:

            oldest_id = seen_order.popleft()
            seen_ids.discard(oldest_id)

        seen_ids.add(message_id)
        seen_order.append(message_id)

        return True

    def process_messages(items):

        new_messages = []

        for item in items:

            message_id = getattr(
                item,
                "id",
                None
            )

            if not remember_message(message_id):
                continue

            author_obj = getattr(
                item,
                "author",
                None
            )

            author = getattr(
                author_obj,
                "name",
                "Unknown"
            )

            body = getattr(
                item,
                "message",
                ""
            )

            author = re.sub(
                r"\s+",
                " ",
                str(author)
            ).strip()

            body = re.sub(
                r"\s+",
                " ",
                str(body)
            ).strip()

            if body:
                new_messages.append((author, body))

        if new_messages:

            output_queue.put((
                "batch",
                new_messages
            ))

    try:

        output_queue.put((
            "system",
            "[YOUTUBE] Chat worker started."
        ))

        while not stop_flag.is_set():

            chat = None

            connection_start = time.monotonic()

            try:

                output_queue.put((
                    "system",
                    "[YOUTUBE] Connecting to live chat..."
                ))

                output_queue.put((
                    "status",
                    "Connecting to YouTube live chat..."
                ))

                # Create a fresh connection.
                chat = pytchat.create(
                    video_id=video_id
                )

                if stop_flag.is_set():
                    break

                if not chat.is_alive():
                    raise RuntimeError(
                        "YouTube chat connection is inactive."
                    )

                connection_start = time.monotonic()

                output_queue.put((
                    "system",
                    "[YOUTUBE] Connected successfully."
                ))

                output_queue.put((
                    "status",
                    "Connected. Waiting for new messages..."
                ))

                # Read messages currently available.
                initial_data = chat.get()

                initial_messages = list(
                    initial_data.sync_items()
                )

                if first_connection:

                    # Ignore messages that existed before startup.
                    for item in initial_messages:

                        message_id = getattr(
                            item,
                            "id",
                            None
                        )

                        remember_message(message_id)

                    first_connection = False

                else:

                    # After reconnecting, process messages that
                    # arrived while the connection was interrupted.
                    process_messages(initial_messages)

                output_queue.put((
                    "system",
                    "[SYSTEM] Monitoring live chat..."
                ))

                # ------------------------------------------
                # MAIN CHAT MONITORING LOOP
                # ------------------------------------------

                while (
                    chat.is_alive()
                    and not stop_flag.is_set()
                ):

                    chat_data = chat.get()

                    incoming = list(
                        chat_data.sync_items()
                    )

                    if incoming:
                        process_messages(incoming)

                    # Reset backoff after a stable connection.
                    if (
                        time.monotonic() - connection_start
                        >= STABLE_CONNECTION_TIME
                    ):
                        retry_count = 0

                    stop_flag.wait(0.25)

                if stop_flag.is_set():
                    break

                # ------------------------------------------
                # CONNECTION TERMINATED
                # ------------------------------------------

                error_message = (
                    "YouTube chat connection became inactive."
                )

                # Ask pytchat for its actual termination error.
                try:

                    raise_status = getattr(
                        chat,
                        "raise_for_status",
                        None
                    )

                    if callable(raise_status):
                        raise_status()

                except Exception as error:
                    error_message = str(error)

                raise RuntimeError(error_message)

            except Exception as error:

                if stop_flag.is_set():
                    break

                retry_count += 1

                # Calculate progressively longer retry delays.
                retry_delay = min(
                    RETRY_BASE_DELAY * (
                        2 ** min(retry_count - 1, 4)
                    ),
                    RETRY_MAX_DELAY
                )

                output_queue.put((
                    "system",
                    "[YOUTUBE DISCONNECTED] " + str(error)
                ))

                output_queue.put((
                    "system",
                    f"[YOUTUBE] Reconnection attempt "
                    f"{retry_count}. Retrying in "
                    f"{retry_delay} seconds..."
                ))

                output_queue.put((
                    "status",
                    f"Connection lost. Reconnecting "
                    f"(attempt {retry_count})..."
                ))

            finally:

                if chat is not None:

                    try:
                        chat.terminate()
                    except Exception:
                        pass

                    chat = None

            if stop_flag.is_set():
                break

            # Wait before creating another connection.
            stop_flag.wait(retry_delay)

        if stop_flag.is_set():

            output_queue.put((
                "system",
                "[YOUTUBE] Chat monitoring stopped manually."
            ))

    except Exception as error:

        if not stop_flag.is_set():

            output_queue.put((
                "system",
                "[CHAT WORKER ERROR] " + str(error)
            ))

            output_queue.put((
                "status",
                "Chat worker error: " + str(error)
            ))

    finally:

        if chat is not None:

            try:
                chat.terminate()
            except Exception:
                pass

        output_queue.put((
            "finished",
            None
        ))


# ==================================================
# GUI COMMUNICATION
# ==================================================

def update_status(text):
    ui_queue.put(("status", text))


def log_system(text):
    ui_queue.put(("system", text))


def process_ui_queue():

    try:

        while True:

            item = ui_queue.get_nowait()

            if item[0] == "status":

                status_var.set(item[1])

            elif item[0] == "system":

                chat_log.config(state="normal")

                chat_log.insert(
                    "end",
                    item[1] + "\n",
                    "system"
                )

                chat_log.config(state="disabled")
                chat_log.see("end")

            elif item[0] == "message":

                author = item[1]
                message = item[2]

                chat_log.config(state="normal")

                chat_log.insert(
                    "end",
                    author,
                    "username"
                )

                chat_log.insert(
                    "end",
                    ": " + message + "\n",
                    "message"
                )

                # Keep only the latest 500 lines.
                line_count = int(
                    chat_log.index("end-1c").split(".")[0]
                )

                if line_count > MAX_LOG_LINES:

                    chat_log.delete(
                        "1.0",
                        f"{line_count - MAX_LOG_LINES}.0"
                    )

                chat_log.config(state="disabled")
                chat_log.see("end")

    except queue.Empty:
        pass

    if root.winfo_exists():
        root.after(100, process_ui_queue)


def update_buttons(running):

    start_btn.config(
        state="disabled" if running else "normal"
    )

    stop_btn.config(
        state="normal" if running else "disabled"
    )


# ==================================================
# TEXT CLEANING
# ==================================================

def clean_text(text):

    if not text:
        return ""

    return re.sub(
        r"\s+",
        " ",
        str(text)
    ).strip()


# ==================================================
# YOUTUBE URL CONVERTER
# ==================================================

def extract_video_id(url):

    url = url.strip()

    if not url:
        raise ValueError(
            "Please paste a YouTube link."
        )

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

        raise ValueError(
            "This does not appear to be a valid YouTube link."
        )

    video_id = None

    path_parts = [
        part for part in parsed.path.split("/")
        if part
    ]

    query = parse_qs(parsed.query)

    if host in ("youtu.be", "www.youtu.be"):

        if path_parts:
            video_id = path_parts[0]

    else:

        if parsed.path in ("/watch", "/live_chat"):

            video_id = query.get(
                "v",
                [None]
            )[0]

        elif (
            len(path_parts) >= 2
            and path_parts[0] in (
                "live",
                "shorts",
                "embed",
                "v"
            )
        ):

            video_id = path_parts[1]

    if not video_id or not re.fullmatch(
        r"[A-Za-z0-9_-]{11}",
        video_id
    ):

        raise ValueError(
            "Could not find a valid YouTube video ID.\n\n"
            "Please paste a YouTube video or livestream URL."
        )

    return video_id


# ==================================================
# POWERSHELL HELPER
# ==================================================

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
        creationflags=getattr(
            subprocess,
            "CREATE_NO_WINDOW",
            0
        )
    )

    if result.returncode != 0:

        raise RuntimeError(
            result.stderr.strip()
            or result.stdout.strip()
            or "PowerShell speech operation failed."
        )

    return result.stdout.strip()


# ==================================================
# WINDOWS ONECORE VOICE DETECTION
# ==================================================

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

    output = run_powershell(
        script,
        timeout=30
    )

    if not output:
        return []

    data = json.loads(output)

    if isinstance(data, dict):
        data = [data]

    voices = []

    for item in data:

        name = str(
            item.get("Name", "")
        ).strip()

        voice_id = str(
            item.get("Id", "")
        ).strip()

        language = str(
            item.get("Language", "")
        ).strip()

        if name and voice_id:

            label = (
                f"{name} ({language})"
                if language
                else name
            )

            voices.append({
                "label": label,
                "name": name,
                "id": voice_id,
                "language": language
            })

    return voices


# ==================================================
# WINDOWS ONECORE SPEECH SYNTHESIS
# ==================================================

def synthesize_with_windows_voice(
    text,
    voice_id,
    speaking_rate
):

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

        run_powershell(
            script,
            timeout=180
        )

        if speech_stop_event.is_set():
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


# ==================================================
# SPEECH WORKER
# ==================================================

def speak_worker(voice_id, speaking_rate, delay):

    while not speech_stop_event.is_set():

        try:

            text = speech_queue.get(
                timeout=0.25
            )

        except queue.Empty:
            continue

        try:

            if speech_stop_event.is_set():
                break

            if not text:
                continue

            update_status(
                "Speaking: " + text[:70]
            )

            synthesize_with_windows_voice(
                text,
                voice_id,
                speaking_rate
            )

            if not speech_stop_event.is_set():

                speech_stop_event.wait(delay)

        except Exception as error:

            update_status(
                "TTS error: " + str(error)
            )

            log_system(
                "[TTS ERROR] " + str(error)
            )

        finally:

            speech_queue.task_done()

    update_status(
        "Speech worker stopped."
    )


# ==================================================
# CHAT PROCESS COMMUNICATION
# ==================================================

def poll_chat_process():

    global chat_running
    global chat_process

    if chat_mp_queue is not None:

        try:

            while True:

                item = chat_mp_queue.get_nowait()

                event = item[0]
                data = item[1]

                if event == "status":

                    update_status(data)

                elif event == "system":

                    log_system(data)

                elif event == "batch":

                    if not chat_running:
                        continue

                    # Display every new message.
                    for author, body in data:

                        ui_queue.put((
                            "message",
                            author,
                            body
                        ))

                    # Speak only the newest message in each batch.
                    if data:

                        author, body = data[-1]

                        if include_username_var.get():

                            spoken_text = (
                                f"{author} says: {body}"
                            )

                        else:

                            spoken_text = body

                        # Keep only the latest waiting message.
                        try:

                            speech_queue.put_nowait(
                                spoken_text
                            )

                        except queue.Full:

                            try:

                                speech_queue.get_nowait()
                                speech_queue.task_done()

                            except queue.Empty:
                                pass

                            try:

                                speech_queue.put_nowait(
                                    spoken_text
                                )

                            except queue.Full:
                                pass

                elif event == "finished":

                    chat_running = False

                    speech_stop_event.set()

                    update_buttons(False)

                    if chat_process is not None:
                        chat_process.join(timeout=0.1)

                    update_status(
                        "Chat reader stopped."
                    )

                    log_system(
                        "[SYSTEM] Chat reader stopped."
                    )

        except queue.Empty:
            pass

    if chat_running and chat_process is not None:

        if not chat_process.is_alive():

            chat_running = False

            speech_stop_event.set()

            update_buttons(False)

            update_status(
                "Chat process ended."
            )

            log_system(
                "[SYSTEM] Chat process ended unexpectedly."
            )

    if root.winfo_exists():

        root.after(
            100,
            poll_chat_process
        )


# ==================================================
# START
# ==================================================

def start():

    global chat_process
    global chat_mp_queue
    global chat_mp_stop
    global speaker_thread
    global chat_running

    if (
        chat_process is not None
        and chat_process.is_alive()
    ):
        return

    original_url = url_var.get().strip()

    try:

        video_id = extract_video_id(
            original_url
        )

    except ValueError as error:

        messagebox.showerror(
            "Invalid YouTube Link",
            str(error)
        )

        return

    try:

        interval = max(
            1,
            min(30, int(interval_var.get()))
        )

    except (ValueError, tk.TclError):

        messagebox.showerror(
            "Invalid Delay",
            "Please enter a delay between 1 and 30 seconds."
        )

        return

    selected_label = voice_var.get()

    voice_id = voice_id_by_label.get(
        selected_label,
        ""
    )

    speed = int(
        rate_var.get()
    )

    speaking_rate = max(
        0.5,
        min(2.0, speed / 175.0)
    )

    # Clear old speech.
    while True:

        try:

            speech_queue.get_nowait()
            speech_queue.task_done()

        except queue.Empty:
            break

    speech_stop_event.clear()

    chat_running = True

    update_buttons(True)

    chat_log.config(state="normal")

    chat_log.insert(
        "end",
        "\n--- New session ---\n",
        "system"
    )

    chat_log.config(state="disabled")
    chat_log.see("end")

    log_system(
        "[SYSTEM] Starting YouTube chat reader..."
    )

    log_system(
        "[SYSTEM] Video ID: " + video_id
    )

    update_status(
        "Starting chat reader..."
    )

    # Create a separate process for pytchat.
    context = mp.get_context("spawn")

    chat_mp_queue = context.Queue()
    chat_mp_stop = context.Event()

    chat_process = context.Process(
        target=youtube_chat_process,
        args=(
            video_id,
            chat_mp_queue,
            chat_mp_stop
        ),
        daemon=True
    )

    speaker_thread = threading.Thread(
        target=speak_worker,
        args=(
            voice_id,
            speaking_rate,
            interval
        ),
        daemon=True
    )

    speaker_thread.start()
    chat_process.start()


# ==================================================
# STOP
# ==================================================

def stop():

    global chat_running

    if not chat_running:
        return

    update_status(
        "Stopping..."
    )

    stop_btn.config(
        state="disabled"
    )

    chat_running = False

    if chat_mp_stop is not None:
        chat_mp_stop.set()

    speech_stop_event.set()

    try:

        winsound.PlaySound(
            None,
            winsound.SND_PURGE
        )

    except Exception:
        pass

    # Force-stop if the worker does not exit.
    root.after(
        1500,
        force_stop_chat_process
    )

    log_system(
        "[SYSTEM] Stop requested."
    )


def force_stop_chat_process():

    global chat_process
    global chat_running

    if (
        chat_process is not None
        and chat_process.is_alive()
    ):

        chat_process.terminate()
        chat_process.join(timeout=1)

    chat_running = False

    update_buttons(False)

    update_status(
        "Stopped."
    )


# ==================================================
# CLEAR CHAT LOG
# ==================================================

def clear_chat_log():

    chat_log.config(state="normal")

    chat_log.delete(
        "1.0",
        "end"
    )

    chat_log.config(state="disabled")


# ==================================================
# VOICE LIST
# ==================================================

def load_voices():

    global windows_voices
    global voice_id_by_label

    windows_voices = []
    voice_id_by_label = {}

    try:

        windows_voices = get_windows_speech_voices()

        labels = [
            "(Windows default)"
        ]

        voice_id_by_label[
            "(Windows default)"
        ] = ""

        for voice in windows_voices:

            label = voice["label"]

            if label in voice_id_by_label:

                label = (
                    f'{label} [{voice["id"]}]'
                )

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
                "Andika was not found."
            )

        else:

            update_status(
                f"Loaded {len(windows_voices)} Windows voices. "
                "Microsoft Andika is ready."
            )

    except Exception as error:

        voice_box["values"] = [
            "(Windows default)"
        ]

        voice_var.set(
            "(Windows default)"
        )

        voice_id_by_label = {
            "(Windows default)": ""
        }

        update_status(
            "Could not load Windows voices: " + str(error)
        )


# ==================================================
# CLOSE APPLICATION
# ==================================================

def close_app():

    global chat_running

    chat_running = False

    speech_stop_event.set()

    if chat_mp_stop is not None:
        chat_mp_stop.set()

    if (
        chat_process is not None
        and chat_process.is_alive()
    ):

        chat_process.terminate()
        chat_process.join(timeout=1)

    try:

        winsound.PlaySound(
            None,
            winsound.SND_PURGE
        )

    except Exception:
        pass

    root.destroy()


# ==================================================
# MAIN GUI
# ==================================================

def main():

    global root
    global url_var
    global rate_var
    global voice_var
    global include_username_var
    global interval_var
    global status_var

    global start_btn
    global stop_btn
    global chat_log
    global voice_box

    root = tk.Tk()

    root.title(APP_TITLE)
    root.geometry("700x800")
    root.minsize(700, 800)

    url_var = tk.StringVar()

    rate_var = tk.IntVar(
        value=175
    )

    voice_var = tk.StringVar(
        value="(Windows default)"
    )

    include_username_var = tk.BooleanVar(
        value=True
    )

    interval_var = tk.IntVar(
        value=3
    )

    status_var = tk.StringVar(
        value="Paste a YouTube livestream link."
    )

    frame = ttk.Frame(
        root,
        padding=10
    )

    frame.pack(
        fill="both",
        expand=True
    )

    # YouTube URL
    ttk.Label(
        frame,
        text="YouTube Video or Livestream URL"
    ).pack(anchor="w")

    ttk.Label(
        frame,
        text="Paste a YouTube link. No API key or browser required.",
        foreground="gray"
    ).pack(
        anchor="w",
        pady=(2, 5)
    )

    url_entry = ttk.Entry(
        frame,
        textvariable=url_var
    )

    url_entry.pack(
        fill="x",
        pady=(0, 12)
    )

    # Voice selector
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

    voice_box.pack(
        anchor="w",
        pady=(4, 8)
    )

    # Username reading
    ttk.Checkbutton(
        frame,
        text="Read usernames before messages",
        variable=include_username_var
    ).pack(
        anchor="w",
        pady=(0, 10)
    )

    # Message delay
    ttk.Label(
        frame,
        text="Delay Between Spoken Messages (seconds)"
    ).pack(anchor="w")

    ttk.Spinbox(
        frame,
        from_=1,
        to=30,
        textvariable=interval_var,
        width=8
    ).pack(
        anchor="w",
        pady=(4, 10)
    )

    # Speech speed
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
    ).pack(
        anchor="w",
        pady=(4, 8)
    )

    # Buttons
    buttons = ttk.Frame(frame)

    buttons.pack(
        anchor="w",
        pady=10
    )

    start_btn = ttk.Button(
        buttons,
        text="Start Reading Chat",
        command=start
    )

    start_btn.pack(
        side="left",
        padx=(0, 8)
    )

    stop_btn = ttk.Button(
        buttons,
        text="Stop",
        command=stop,
        state="disabled"
    )

    stop_btn.pack(
        side="left"
    )

    ttk.Button(
        buttons,
        text="Clear Chat Log",
        command=clear_chat_log
    ).pack(
        side="left",
        padx=(8, 0)
    )

    ttk.Separator(frame).pack(
        fill="x",
        pady=8
    )

    # Chat log
    ttk.Label(
        frame,
        text="Live Chat Log"
    ).pack(anchor="w")

    chat_frame = ttk.Frame(frame)

    chat_frame.pack(
        fill="both",
        expand=True,
        pady=(5, 8)
    )

    chat_scrollbar = ttk.Scrollbar(
        chat_frame,
        orient="vertical"
    )

    chat_scrollbar.pack(
        side="right",
        fill="y"
    )

    chat_log = tk.Text(
        chat_frame,
        wrap="word",
        state="disabled",
        yscrollcommand=chat_scrollbar.set,
        height=24,
        font=("Segoe UI", 24),
        bg="#1E1E1E",
        fg="#FFFFFF",
        insertbackground="white",
        relief="flat"
    )

    chat_log.pack(
        side="left",
        fill="both",
        expand=True
    )

    chat_scrollbar.config(
        command=chat_log.yview
    )

    chat_log.tag_config(
        "username",
        foreground="#00BFFF",
        font=("Segoe UI", 24, "bold")
    )

    chat_log.tag_config(
        "message",
        foreground="#FFFFFF",
        font=("Segoe UI", 24)
    )

    chat_log.tag_config(
        "system",
        foreground="#AAAAAA",
        font=("Segoe UI", 24, "italic")
    )

    # Status
    ttk.Label(
        frame,
        textvariable=status_var,
        wraplength=700
    ).pack(
        anchor="w",
        pady=(4, 8)
    )

    # OBS instructions
    ttk.Label(
        frame,
        text=(
            "OBS: Capture Desktop Audio or add an "
            "Audio Output Capture source to hear the speech."
        ),
        wraplength=700
    ).pack(anchor="w")

    ttk.Label(
        frame,
        text=(
            "The livestream must be active and have "
            "public live chat enabled."
        ),
        foreground="gray",
        wraplength=700
    ).pack(
        anchor="w",
        pady=(5, 0)
    )

    # Initialize voices
    load_voices()

    # Start background polling
    root.after(
        100,
        process_ui_queue
    )

    root.after(
        100,
        poll_chat_process
    )

    root.protocol(
        "WM_DELETE_WINDOW",
        close_app
    )

    root.mainloop()


# ==================================================
# APPLICATION ENTRY POINT
# Required for Windows multiprocessing.
# ==================================================

if __name__ == "__main__":

    mp.freeze_support()

    main()

#!/usr/bin/env python3
"""Render scripts/intro-studio/index.html (JavaScript Canvas animation) to MP4 video.

Uses headless Google Chrome via Chrome DevTools Protocol (stdlib-only WebSocket client)
for pixel-exact 60fps JavaScript frame capture, synthesizes a matching stereo cinema
audio signature, and encodes a compact H.264 MP4 with FFmpeg.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STUDIO_DIR = Path(__file__).resolve().parent
DURATION = 3.20
FPS = 60
WIDTH = 1280
HEIGHT = 720


def find_chrome() -> str:
    candidates = [
        os.environ.get('CHROME_BIN', ''),
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        '/Applications/Chromium.app/Contents/MacOS/Chromium',
        shutil.which('google-chrome') or '',
        shutil.which('chromium') or '',
        shutil.which('chromium-browser') or '',
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise RuntimeError('Google Chrome / Chromium bulunamadı.')


def find_ffmpeg() -> str:
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass
    exe = shutil.which('ffmpeg')
    if exe:
        return exe
    raise RuntimeError('FFmpeg bulunamadı.')


class SimpleCDPClient:
    """Minimal RFC 6455 WebSocket client for local Chrome DevTools Protocol."""

    def __init__(self, ws_url: str):
        assert ws_url.startswith('ws://')
        rest = ws_url[5:]
        host_port, path = rest.split('/', 1)
        path = '/' + path
        host, port_s = host_port.split(':', 1)
        self.sock = socket.create_connection((host, int(port_s)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        req = (
            f'GET {path} HTTP/1.1\r\n'
            f'Host: {host_port}\r\n'
            f'Upgrade: websocket\r\n'
            f'Connection: Upgrade\r\n'
            f'Sec-WebSocket-Key: {key}\r\n'
            f'Sec-WebSocket-Version: 13\r\n\r\n'
        )
        self.sock.sendall(req.encode('ascii'))
        buf = b''
        while b'\r\n\r\n' not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError('WebSocket handshake failed')
            buf += chunk
        if b'101' not in buf.split(b'\r\n', 1)[0]:
            raise RuntimeError(f'WebSocket handshake rejected: {buf[:200]!r}')
        self.buf = buf.split(b'\r\n\r\n', 1)[1]
        self.msg_id = 0

    def _recv_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError('CDP socket closed')
            self.buf += chunk
        out = self.buf[:n]
        self.buf = self.buf[n:]
        return out

    def send_text(self, text: str) -> None:
        payload = text.encode('utf-8')
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x81])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack('!H', length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack('!Q', length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_message(self) -> dict:
        chunks = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack('!H', self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack('!Q', self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b''
            data = self._recv_exact(length)
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:
                raise EOFError('CDP closed')
            if opcode == 0x9:  # ping -> pong
                continue
            chunks.append(data)
            if fin:
                return json.loads(b''.join(chunks).decode('utf-8'))

    def call(self, method: str, params: dict | None = None) -> dict:
        self.msg_id += 1
        cid = self.msg_id
        self.send_text(json.dumps({'id': cid, 'method': method, 'params': params or {}}))
        while True:
            msg = self.recv_message()
            if msg.get('id') == cid:
                if 'error' in msg:
                    raise RuntimeError(f"CDP error {method}: {msg['error']}")
                return msg.get('result', {})

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def synthesize_studio_audio(wav_path: Path, duration: float = DURATION, sample_rate: int = 48000) -> None:
    """Synthesize a crisp, theater-style stereo Mavie sonic logo (sub-boom + glass chord)."""
    n_samples = int(duration * sample_rate)
    # D-minor9 shimmering cinema chord frequencies (Hz)
    chord = [146.83, 220.00, 293.66, 349.23, 440.00, 523.25, 659.25]
    frames = bytearray(n_samples * 4)  # stereo 16-bit PCM

    for i in range(n_samples):
        t = i / sample_rate

        # 1. Opening velvet shimmer swell (0.05s - 1.25s)
        swell_env = 0.0
        if 0.04 <= t <= 1.65:
            p = (t - 0.04) / 1.15
            swell_env = (p ** 1.6) if p < 1.0 else math.exp(-(t - 1.19) * 4.5)
        swell = 0.0
        if swell_env > 1e-4:
            swell = (
                0.28 * math.sin(2 * math.pi * 110.0 * t)
                + 0.16 * math.sin(2 * math.pi * 220.0 * t)
                + 0.10 * math.sin(2 * math.pi * (329.63 + 12.0 * t) * t)
            ) * swell_env * 0.42

        # 2. Iconic aperture-lock cinema sub-boom at t = 1.18s
        boom = 0.0
        if t >= 1.16:
            dt = t - 1.16
            attack = min(1.0, dt / 0.018)
            decay = math.exp(-dt * 2.4)
            # Pitch drop from 92Hz -> 44Hz
            freq = 44.0 + 48.0 * math.exp(-dt * 11.0)
            phase = 2 * math.pi * (44.0 * dt + (48.0 / 11.0) * (1.0 - math.exp(-dt * 11.0)))
            boom = (0.85 * math.sin(phase) + 0.25 * math.sin(2 * phase)) * attack * decay * 0.56

        # 3. Luminous obsidian glass chord bloom at t = 1.38s (wordmark reveal)
        pad_l = 0.0
        pad_r = 0.0
        if t >= 1.32:
            dt = t - 1.32
            att = min(1.0, dt / 0.18)
            dec = math.exp(-dt * 1.35)
            env = att * dec * 0.22
            for idx, f in enumerate(chord):
                detune = 1.0 + (idx - 3) * 0.0011
                v_l = math.sin(2 * math.pi * f * dt)
                v_r = math.sin(2 * math.pi * f * detune * dt + 0.35 * idx)
                weight = 1.0 / (1.0 + idx * 0.28)
                pad_l += v_l * weight * env
                pad_r += v_r * weight * env

        # 4. Crisp cyan chime ping on "." dot pop at t = 1.84s
        chime = 0.0
        if t >= 1.82:
            dt = t - 1.82
            chime = (
                0.65 * math.sin(2 * math.pi * 1174.66 * dt)
                + 0.35 * math.sin(2 * math.pi * 1760.00 * dt)
            ) * min(1.0, dt / 0.008) * math.exp(-dt * 5.2) * 0.24

        # Master fade out into seamless transition
        master = 1.0
        if t > duration - 0.35:
            master = max(0.0, (duration - t) / 0.35)

        left = max(-0.96, min(0.96, (swell + boom + pad_l + chime * 0.92) * master))
        right = max(-0.96, min(0.96, (swell + boom + pad_r + chime * 1.08) * master))
        struct.pack_into('<hh', frames, i * 4, int(left * 32767), int(right * 32767))

    with wave.open(str(wav_path), 'wb') as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))


def render_intro_video(output_mp4: Path, preview_dir: Path | None = None) -> None:
    chrome = find_chrome()
    ffmpeg = find_ffmpeg()

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(STUDIO_DIR), **kwargs)

        def log_message(self, format, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler)
    http_port = httpd.server_address[1]
    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        cdp_port = s.getsockname()[1]

    with tempfile.TemporaryDirectory(prefix='mavie-intro-render-') as tmp:
        tmp_path = Path(tmp)
        frames_dir = tmp_path / 'frames'
        frames_dir.mkdir()
        profile_dir = tmp_path / 'chrome-profile'
        wav_path = tmp_path / 'intro_audio.wav'
        synthesize_studio_audio(wav_path)

        url = f'http://127.0.0.1:{http_port}/index.html?render=1&w={WIDTH}&h={HEIGHT}'
        chrome_proc = subprocess.Popen(
            [
                chrome,
                '--headless=new',
                f'--remote-debugging-port={cdp_port}',
                f'--user-data-dir={profile_dir}',
                f'--window-size={WIDTH},{HEIGHT}',
                '--no-first-run',
                '--no-default-browser-check',
                '--disable-gpu-sandbox',
                '--hide-scrollbars',
                url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            ws_url = None
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(f'http://127.0.0.1:{cdp_port}/json', timeout=1) as resp:
                        targets = json.loads(resp.read().decode('utf-8'))
                    for t in targets:
                        if t.get('type') == 'page' and 'index.html' in t.get('url', ''):
                            ws_url = t.get('webSocketDebuggerUrl')
                            break
                    if ws_url:
                        break
                except Exception:
                    time.sleep(0.1)
            if not ws_url:
                raise RuntimeError('Chrome CDP hedefi bulunamadı.')

            cdp = SimpleCDPClient(ws_url)
            try:
                # Wait until intro.js exposes captureIntroFrameDataURL
                for _ in range(80):
                    res = cdp.call('Runtime.evaluate', {
                        'expression': 'typeof window.captureIntroFrameDataURL === "function"',
                        'returnByValue': True,
                    })
                    if res.get('result', {}).get('value') is True:
                        break
                    time.sleep(0.05)
                else:
                    raise RuntimeError('intro.js yüklenemedi.')

                total_frames = int(round(DURATION * FPS))
                preview_frames = {int(0.65 * FPS), int(1.30 * FPS), int(2.25 * FPS)}
                for idx in range(total_frames):
                    t_sec = idx / FPS
                    res = cdp.call('Runtime.evaluate', {
                        'expression': f'window.captureIntroFrameDataURL({t_sec:.6f})',
                        'returnByValue': True,
                    })
                    data_url = res.get('result', {}).get('value', '')
                    if not data_url.startswith('data:image/png;base64,'):
                        raise RuntimeError(f'Frame {idx} capture failed')
                    png_bytes = base64.b64decode(data_url.split(',', 1)[1])
                    frame_file = frames_dir / f'frame_{idx:04d}.png'
                    frame_file.write_bytes(png_bytes)
                    if preview_dir is not None and idx in preview_frames:
                        preview_dir.mkdir(parents=True, exist_ok=True)
                        (preview_dir / f'intro_preview_{idx:04d}.png').write_bytes(png_bytes)
            finally:
                cdp.close()
        finally:
            chrome_proc.terminate()
            try:
                chrome_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                chrome_proc.kill()
            httpd.shutdown()

        output_mp4.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            ffmpeg,
            '-y',
            '-framerate', str(FPS),
            '-i', str(frames_dir / 'frame_%04d.png'),
            '-i', str(wav_path),
            '-c:v', 'libx264',
            '-profile:v', 'main',
            '-level', '4.0',
            '-pix_fmt', 'yuv420p',
            '-crf', '21',
            '-preset', 'medium',
            '-c:a', 'aac',
            '-b:a', '128k',
            '-ac', '2',
            '-movflags', '+faststart',
            '-shortest',
            str(output_mp4),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def main() -> None:
    targets = [
        ROOT / 'public' / 'mavie-intro.mp4',
        ROOT / 'android' / 'app' / 'src' / 'main' / 'res' / 'raw' / 'mavie_intro.mp4',
        ROOT / 'apple' / 'iOS' / 'mavie-intro.mp4',
        ROOT / 'website' / 'mavie-intro.mp4',
    ]
    preview_dir = Path(os.environ['MAVIE_INTRO_PREVIEW_DIR']) if os.environ.get('MAVIE_INTRO_PREVIEW_DIR') else None
    primary = targets[0]
    t0 = time.perf_counter()
    render_intro_video(primary, preview_dir=preview_dir)
    for dst in targets[1:]:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(primary, dst)
    elapsed = time.perf_counter() - t0
    size_kb = primary.stat().st_size / 1024.0
    print(f'Rendered Mavie intro video: {primary} ({size_kb:.1f} KB) in {elapsed:.1f}s -> synced to {len(targets)} targets.')


if __name__ == '__main__':
    main()

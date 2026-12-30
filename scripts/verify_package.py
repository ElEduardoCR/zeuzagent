"""Exercise the frozen applications using temporary data and loopback only."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request


def main():
    root = Path(__file__).resolve().parents[1]
    agent = root / "dist" / ("ZeuzAgent.exe" if os.name == "nt" else "Zeuz Agent.app/Contents/MacOS/ZeuzAgent")
    from zeuzagent import __version__
    environment = {**os.environ, "QT_QPA_PLATFORM": "windows" if os.name == "nt" else "offscreen",
                   "QT_QUICK_BACKEND": "software", "QT_QUICK_CONTROLS_STYLE": "Basic"}
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        programs = directory / "programs"
        programs.mkdir()
        content = "O1000\nG21 G90\nM30\n"
        # Keep the fixture identical on Windows (text mode translates LF to CRLF).
        (programs / "O1000.nc").write_bytes(content.encode("ascii"))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        configuration = directory / "config.json"
        configuration.write_text(json.dumps({
            "name": "Isolated CI fixture", "programs_dir": str(programs),
            "host": "127.0.0.1", "port": port, "api_token": "ci-fixture-token",
            "pairing_code": "123456", "discovery": False,
            "program_server_host": "", "program_server_port": 5000,
        }))
        process = subprocess.Popen([str(agent), "--config", str(configuration), "--no-tray"],
                                   cwd=directory, env=environment, start_new_session=os.name != "nt")
        try:
            deadline = time.monotonic() + 90
            while True:
                if process.poll() is not None:
                    raise RuntimeError("The packaged Agent quit before serving its API")
                try:
                    request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/programs/content?path=O1000.nc",
                                                     headers={"Authorization": "Bearer ci-fixture-token"})
                    with urllib.request.urlopen(request, timeout=1) as response:
                        preview = json.load(response)
                    assert preview["content"] == content
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=2) as health:
                        status = json.load(health)
                    assert status["ok"] and status["version"] == __version__
                    print(f"{sys.platform}: Zeuz Agent {__version__} started and read O1000.nc")
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Packaged Agent did not answer its loopback API")
                    time.sleep(.3)
        finally:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


if __name__ == "__main__":
    main()

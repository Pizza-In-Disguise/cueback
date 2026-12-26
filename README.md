# CueBack online

The small site behind a client's private link. It keeps working when the composer's computer is off.
It holds no films or notes in its code: the composer's CueBack sends each film here, and collects what the client says.

Runs anywhere that runs Python 3.11 or newer and has a disk. On Render:

| Setting | Value |
|---|---|
| Build command | `pip install -r requirements.txt` |
| Start command | `python server.py` |
| Health check | `/api/health` |
| Disk | mounted at `/var/data` (needs a paid plan) |
| `CUEBACK_DATA` | `/var/data` |
| `CUEBACK_KEY` | a long random secret, 24 characters or more |

Then in CueBack: open a film, **Show the director**, and give it the site's address and that key, once.

Never put the key in this folder or in GitHub.

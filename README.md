# CueBack online

The small site behind a client's private link. It keeps working when the composer's computer is off.
It holds no films or notes in its code: the composer's CueBack sends each film here, and collects what the client says.

Runs anywhere that runs Python 3.11 or newer. On Render:

| Setting | Value |
|---|---|
| Build command | `pip install -r requirements.txt` |
| Start command | `python3 server.py` |
| `CUEBACK_KEY` | a long random secret, 24 characters or more |

It also needs somewhere to keep things. Either:

**Free:** a *private* GitHub repository (with a README in it, so it isn't empty) keeps the films and notes.

| Setting | Value |
|---|---|
| `CUEBACK_GITHUB_REPO` | `owner/name` of that private repository |
| `CUEBACK_GITHUB_TOKEN` | a fine-grained token for that repository only, with Contents: read and write |

A free site sleeps when nobody uses it and takes up to a minute to wake.

**Emails (optional, with the free set-up):** put `for-films-repo/cueback-alerts.yml` in the private repository as `.github/workflows/cueback-alerts.yml`. GitHub then emails its owner when a client has left notes: about 5 minutes after they stop, or straight away when they say they're done.

**Or a disk** (paid): mount it at `/var/data` and set `CUEBACK_DATA` to `/var/data`.

Then in CueBack: open a film, **Show the director**, and give it the site's address and key, once.

Never put the key or the token in this folder or in GitHub.

# Algrow Realtime Dashboard

All your YouTube channels on one live screen, with a log of the views every video got in every hour.

YouTube Studio shows you one channel at a time. This shows all of them together:

- **Live:** views in the last 60 minutes, 24 hours and 48 hours, for each channel and all of them added up
- **Any dates:** pick a first and last day and the numbers, the graph and the top videos follow
- **Climbing now:** the videos gaining the most right now, and how many times their usual hour they are running at
- **Hourly log:** every hour since you started it, which videos got the views, and a download for Excel or Google Sheets
- **Alerts:** a notification when a video takes off (3 times its usual hour)

It is free with an [Algrow](https://algrow.online) plan. Everything it logs stays on your computer.

## Start it

You need Python 3.9 or newer ([download](https://www.python.org/downloads/)). There is nothing else to install.

```
git clone https://github.com/samalgrow/algrow-realtime-dashboard
cd algrow-realtime-dashboard
python3 dashboard.py
```

On Windows, type `python` instead of `python3`.

The dashboard opens at http://localhost:4747. Paste your Algrow API key ([get your key](https://algrow.online/settings?tab=api-keys)) and the channels you connected on Algrow are added for you. Add any other channel by its @handle.

**Or let your AI do it.** Paste this into Claude Code, Codex or Cursor:

```text
Set up https://github.com/samalgrow/algrow-realtime-dashboard on this computer and start it.
Read the README first. I will paste my API key into the page myself, so don't ask me for it.
```

## Good to know

- **The log starts when you start it.** YouTube doesn't give out past hours, so the first views show up after about 10 minutes and the graph fills from there.
- **Keep it running.** It logs while the program is open and the computer is awake. When it was off, the views it missed are shared evenly over those hours and shown paler, marked as estimated.
- **It is close to live, not to the second.** It checks every 10 minutes, and YouTube itself updates public view counts in steps.
- **It shows public numbers.** Watch time, click rate and revenue are only in YouTube Studio.
- **Videos and Shorts are counted.** Past live streams are not.
- **Channels with more than 1,000 videos:** the newest 30 videos and 30 Shorts are read every 10 minutes and all the others every 6 hours. On smaller channels all the others are read every hour.
- **Channels with many thousands of videos:** the full list can be too long to read in one go. Then the newest 1,000 videos and 1,000 Shorts are logged.

## What it uses from your plan

About 200 live lookups a day for each channel, or about 310 if it posts both videos and Shorts. Starter has 25,000 a day, so that is room for at least 80 channels. See your limits at https://algrow.online/mcp-api/limits.

## Your data

Everything is in one file, `data/dashboard.db`, a normal SQLite database that also holds your API key. Don't share that file. Copy it to move your log to another computer.

Removing a channel from the dashboard keeps its log. Add it again and it is all still there.

## Run it all day on a server

```
python3 dashboard.py --no-browser
```

Then open it from your own computer through SSH: `ssh -L 4747:localhost:4747 you@your-server`, and go to http://localhost:4747.

`--host` opens it on another address. There is no login, so anyone who can reach that address can see the dashboard and change its channels. Only use it on a private network.

## For developers

`dashboard.py` is the whole program and `web/` is the page. Tests: `python3 -m unittest`.

MIT licence.

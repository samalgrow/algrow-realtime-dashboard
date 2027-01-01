# Algrow Realtime Dashboard

All your YouTube channels on one live screen, with a log of the views every video got in every hour.

![The dashboard with ten channels over the last 48 hours: views and how much they are up or down, a bar for every hour and the newest videos](docs/dashboard.png)

YouTube Studio shows you one channel at a time. This shows all of them together:

- **Live:** views in the last 60 minutes and in the time you pick, for each channel and all of them added up, and how much that is up or down on before
- **Any time:** 24 hours, 48 hours, 7 days or your own dates. The numbers, the graph, the channels and the videos all follow
- **Videos:** the ones climbing above their usual, the most viewed, or your newest
- **Hourly log:** every day and hour since you started it, which videos got the views, and a download for Excel or Google Sheets
- **Alerts:** a notification when a video takes off (3 times its usual hour)

It is free with an [Algrow](https://algrow.online) plan. Everything it logs stays on your computer, unless you ask Algrow to log too.

## It doesn't link your channels together

If you run several channels and want to keep them apart, this is safe to use with all of them:

- **No Google or YouTube sign-in.** It never asks for one and has nowhere to enter one. It can't touch your channels.
- **Only public numbers.** It reads the view counts anyone can see on YouTube, so nothing shows who owns a channel. You can add any channel, yours or not.
- **YouTube never hears from your computer.** Every number and picture comes through Algrow, and the page is blocked from loading anything from any other site. YouTube can't see that one person is watching these channels.
- **Your list stays with you.** It is in a file on your computer. Algrow gets the requests, made with your key, and passes nothing about you on to YouTube. Only if you switch on "Log while this computer is off" does Algrow store the list, under your account. Nobody else can see it.

One thing to know: clicking a video opens it on YouTube in your browser, like any link.

## Set it up

Paste this into Claude Code, Codex, Cursor or any AI agent that can run commands on your computer:

```text
Set up https://github.com/samalgrow/algrow-realtime-dashboard on this computer.
Follow its AGENTS.md. Do everything yourself and only ask me for my API key.
```

It installs what is missing, keeps the dashboard running in the background, and gives you the link. You need an Algrow plan or the $1 trial, and an API key: https://algrow.online/settings?tab=api-keys

After that, ask your agent things like "which videos got the most views between 6 and 9 pm yesterday?". It reads the log for you.

**By hand:** with Python 3.9 or newer ([download](https://www.python.org/downloads/)),

```
git clone https://github.com/samalgrow/algrow-realtime-dashboard
cd algrow-realtime-dashboard
python3 dashboard.py --install
```

then open http://localhost:4747 and paste your key. On Windows, type `python` instead of `python3`. Leave out `--install` to run it only while the window is open.

## Good to know

- **The log starts when you start it.** YouTube doesn't give out past hours, so the first views show up after about 10 minutes and the graph fills from there.
- **It logs while the computer is on and awake.** When it was off, the views it missed are shared evenly over those hours and shown paler, marked as estimated.
- **Or Algrow logs while it is off.** Open "Edit channels" and switch on "Log while this computer is off". Algrow then reads every video of your channels every hour too, and the dashboard fetches the hours it missed when it is back on. Set it up on a new computer with the same account and that log comes back. There are 1,000 spots for channels, first come first served, and up to 50 for one account. Switch it off and Algrow stops.
- **It is close to live, not to the second.** It checks every 10 minutes, and YouTube itself updates public view counts in steps.
- **It shows public numbers.** Watch time, click rate and revenue are only in YouTube Studio.
- **Videos and Shorts are counted.** With both on your channels, "All / Videos / Shorts" at the top switches the whole page. Past live streams are not counted.
- **Channels with more than 1,000 videos:** the newest 30 videos and 30 Shorts are read every 10 minutes and all the others every 6 hours. On smaller channels all the others are read every hour.
- **Channels with many thousands of videos:** the full list can be too long to read in one go. Then the newest 1,000 videos and 1,000 Shorts are logged.

## What it uses from your plan

About 200 live lookups a day for each channel, or about 310 if it posts both videos and Shorts. Starter has 25,000 a day, so that is room for at least 80 channels. See your limits at https://algrow.online/mcp-api/limits.

## Your data

Everything is in the `data` folder: the log in `dashboard.db`, a normal SQLite database that also holds your API key, and the pictures. Don't share that folder. To move your log to another computer, stop the dashboard (`--uninstall`) and copy the whole folder.

A year of a few busy channels takes about 100 MB.

Removing a channel from the dashboard keeps its log. Add it again and it is all still there.

## On a server

Run the same `--install` there, then open it from your own computer through SSH: `ssh -L 4747:localhost:4747 you@your-server`, and go to http://localhost:4747. On Linux, `loginctl enable-linger` keeps it running after you log out.

`--host` opens it on another address. There is no login, so anyone who can reach that address can see the dashboard and change its channels. Only use it on a private network.

## For developers

See [AGENTS.md](AGENTS.md).

MIT licence.

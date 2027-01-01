# For AI agents

You are most likely here because someone asked you to set this dashboard up, or to answer questions from it. It shows live and hourly YouTube views for all their channels. One Python file, no packages, data in one SQLite file on their computer.

## Set it up

Do all of it yourself. The user only has to give the API key.

1. **Python 3.9 or newer.** Check `python3 --version` (`python --version` on Windows). Missing or older: install it (`brew install python`, `winget install Python.Python.3.13`, or the system's package manager).
2. **Clone into the home folder.** On a Mac, not into Desktop, Documents or Downloads: macOS stops background programs from reading those.
   ```
   cd ~ && git clone https://github.com/samalgrow/algrow-realtime-dashboard && cd algrow-realtime-dashboard
   ```
3. **Start it in the background.** It starts now and at every sign-in, on macOS, Windows and Linux. No admin rights needed. Safe to run again. On a Linux server also run `loginctl enable-linger` (with `sudo` and the user name if it is refused), or it stops when the user logs out.
   ```
   python3 dashboard.py --install
   ```
4. **The API key.** Send the user this, with both links:
   > Copy a key from https://algrow.online/settings?tab=api-keys and paste it at http://localhost:4747

   Prefer that to asking for the key in the chat. If they already gave you one, set it for one command instead: `ALGROW_API_KEY=... python3 dashboard.py --install`. Don't write it into a file, a commit or your reply. It needs an Algrow plan or the $1 trial.
5. **Check it.** `curl -s http://localhost:4747/api/live` should show `"has_key": true`, a `channels` list, and `"error": null` on each. The channels the user connected on Algrow are added by themselves.
6. **Add any others:** `curl -s -X POST http://localhost:4747/api/channels -d '{"channel": "@handle"}'`

Then tell the user: it is at http://localhost:4747, the first views show up after about 10 minutes, and it logs while the computer is on and awake.

`views` at 0 in the first 10 minutes is normal: the first check only sets the starting counts.

If they ask whether this links their channels together: no. There is no Google sign-in, it reads only public numbers, and neither the program nor the page contacts YouTube: everything comes through Algrow's API. The page's `Content-Security-Policy` blocks every other site. Only a click on a video opens YouTube, in their own browser. Keep it that way: don't add anything that loads from YouTube or Google, and don't open their videos for them.

**Logging while the computer is off.** Algrow can log the same channels every hour too, and the dashboard fetches the hours it missed. It is off by default because Algrow then stores the list of channels under the user's account, so ask before you switch it on: `curl -s -X POST http://localhost:4747/api/hosted -d '{"on": true}'`. `"hosted": null` means it isn't open for this account yet. `waiting` = channels without a spot (1,000 in all, first come first served). `{"on": false}` stops it.

## Answer questions from it

All local, JSON, no login. Times are seconds since 1970 (UTC). Channel ids start with `UC`.

| Ask | For |
|---|---|
| `GET /api/live?channel=UC...&hours=24` | views in the last hour (`h1`) and in the last `hours` (24, 48 or 168: `views`), `h1_change` and `change` = percent more or less than the same hour yesterday and the same time before (null when the log is too short), the same for every channel, views per hour, and the videos. `order=climbing` (default; the first `climbing` of them are above their usual or new), `top` or `newest`. `times` = how many times its usual hour. Leave out `channel` for all of them, add `videos=50` for only the first 50 |
| `kind=short` or `kind=long` on any of these | only Shorts, or only normal videos |
| `GET /api/live?from=T&to=T` | the same between two times, most viewed videos first |
| `GET /api/channels` | every channel, also the removed ones (`active: 0`), and `hosted`: whether Algrow logs them too |
| `GET /api/log?channel=UC...` | hour by hour, newest first, with each hour's top video. `older` is the `before` of the next page |
| `GET /api/hour?hour=T` | every video that gained views in that hour |
| `GET /hourly-views.csv?from=T&to=T` | the log as a spreadsheet, all of it without dates. Excel shows about 1 million rows |
| `POST /api/channels/remove` `{"id": "UC..."}` | take a channel off; its log is kept, and `/api/channels/restore` puts it back |

Or read `data/dashboard.db` with SQL (read only while it runs). `hourly_views` (video_id, hour, channel_id, views) is the log; join `videos` and `channels` for names. For long periods `log_channels` (hour, channel_id, views) has the same views added up per channel:

```sql
SELECT datetime(l.hour, 'unixepoch', 'localtime') AS hour, c.title, l.views
FROM log_channels l JOIN channels c ON c.id = l.channel_id
ORDER BY l.hour DESC;
```

An hour in `estimated_hours` was not measured: the dashboard was off, and the views it missed were shared evenly. Say so when you use one.

## When something is wrong

| You see | Do |
|---|---|
| `Invalid or inactive API key` | the user makes a new key at the link above and pastes it with "Change key" at the top of the page |
| an error about a plan or subscription | https://algrow.online/settings/subscription |
| `Daily API request limit reached` | nothing: it goes on by itself when the limit resets |
| `Another program is using port 4747` | add `--port 4748` to the command, and use that port in every address |
| set up but doesn't answer | read `data/dashboard.log` |
| hours marked as estimated | the computer was asleep or off. Suggest "Log while this computer is off" (above), or a computer that stays on |

Update: `git pull && python3 dashboard.py --install`. It keeps the log, the key, the port and the host. Stop for good: `python3 dashboard.py --uninstall` (the log is kept).

## Don't

- Don't commit or share `data/`: it holds the user's API key. It is in `.gitignore`.
- Don't open it to the internet or use `--host 0.0.0.0`: there is no login.
- Don't check more often than every 10 minutes. YouTube updates its counts in steps, so it adds nothing and uses up the user's daily limit.

## Changing the code

`dashboard.py` is the whole program: `Store` (the database and the counting rules), `Algrow` (the API), `Checker` (the two loops), `Views` (what the page shows), then the web server. `web/` is the page, plain HTML, CSS and JavaScript. Keep it free of packages. Run `python3 -m unittest`, and add a test when you touch the counting rules.

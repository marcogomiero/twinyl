# 🎧 twinyl

twinyl keeps the saved albums of an Apple Music library and a Spotify library in step. Add an album on one service and it appears on the other. Remove it, and the removal follows where the services allow it.

It is a single Python script with two dependencies, meant to run from the command line or from cron. Only albums are handled. Songs, playlists and followed artists are out of scope.

## 🚧 Status

Early version. The sync logic, the matching rules and the service clients are covered by unit tests, and the calls to Apple and Spotify follow their public documentation. Run it without `--apply` first and read the report before letting it write anything.

## ⚙️ How it works

Each run reads both libraries and compares them with a state file that lists the albums twinyl has already paired. The state is what separates the two cases that look the same from outside: an album that is missing on one side because it was removed, and an album that was never copied.

1. Albums present on both sides but not yet paired are paired as they are. Nothing is added or removed for them. This is why the first run is safe.
2. Albums present on one side only, and not paired, are looked up on the other service and added there.
3. Paired albums that disappeared from one side are removed from the other, subject to the limits below.
4. Pairs that disappeared from both sides are dropped from the state.

An album is looked up by its UPC first. When the UPC finds nothing, twinyl searches by title and artist and accepts a result only if both match after normalising case, accents and punctuation. An album with no match is listed in the report as not found and is retried on the next run.

### Directions

| `--direction`      | Additions                      | Removals                                      |
|--------------------|--------------------------------|-----------------------------------------------|
| `apple-to-spotify` | Apple Music to Spotify         | Apple Music to Spotify                        |
| `spotify-to-apple` | Spotify to Apple Music         | Listed only, see below                        |
| `both`             | Both ways                      | Apple Music to Spotify, the other way listed  |

`apple-to-spotify` is the default and treats Apple Music as the master. A Spotify-only album is never removed: twinyl only removes albums it paired earlier.

## ⚠️ Limitations

Apple Music's public API can add albums to a library but has no call to remove them. A removal made on Spotify therefore cannot be mirrored automatically. twinyl prints these albums with a `!` and leaves the pair in the state, so they are reported on every run until you delete them in the Music app.

Other things to know:

- The Apple Music library lists an album as soon as one of its songs is saved. twinyl treats an album as saved only when all its tracks are in the library. Use `--include-partial` to count those too.
- Albums uploaded from your own files have no catalog entry and are skipped.
- A different edition of the same album (deluxe, remaster, regional release) has a different UPC and often a different title. Such albums can end up unmatched or matched to the wrong edition. The report shows what was done.
- An album that was just added can take a while to show up in the other library. A pair younger than six hours is not treated as removed.
- A library that failed to load completely looks like a mass removal. twinyl refuses to remove more than 10 albums in one run, and exits with status 2 when the plan is larger. Raise the limit with `--max-removals` after checking the report.

## 📋 Requirements

- Python 3.9 or newer
- An Apple Music subscription and a membership in the Apple Developer Program, which is needed to create a MusicKit key
- A Spotify Premium account. Spotify requires Premium for apps in development mode, and such an app is limited to five authorized users

## 📦 Installation

```
git clone https://github.com/marcogomiero/twinyl.git
cd twinyl
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

## 🔑 Credentials

### Apple Music

Create a MusicKit private key in the Apple Developer account and download the `.p8` file. Note the key id and the team id, then export:

```
export APPLE_TEAM_ID=ABCDE12345
export APPLE_KEY_ID=KEY1234567
export APPLE_KEY_FILE=~/AuthKey_KEY1234567.p8
```

twinyl signs a short-lived developer token from the key on every run. The user token, which gives access to your library, is obtained once in the browser:

```
./twinyl.py auth apple
```

A page opens on `127.0.0.1`. Click the button, sign in to Apple Music and allow access. The token is sent to the twinyl process only. If requests start failing with an authorization error months later, run the command again.

### Spotify

Create an app in the Spotify developer dashboard and add this redirect URI, exactly as written:

```
http://127.0.0.1:8888/callback
```

Spotify does not accept `localhost` as a redirect URI, only the loopback address. If port 8888 is taken, pick another one in both places (`--port` on the command line, the same port in the dashboard). Then export the client id and sign in:

```
export SPOTIFY_CLIENT_ID=0123456789abcdef0123456789abcdef
./twinyl.py auth spotify
```

The sign-in uses the authorization code flow with PKCE, so there is no client secret to store. The requested scopes are `user-library-read` and `user-library-modify`.

## ▶️ Usage

Show what would change. Nothing is written:

```
./twinyl.py sync
```

Example output:

```
+ Spotify      Radiohead - In Rainbows
+ Spotify      Khruangbin - Mordechai
- Spotify      Beach House - Teen Dream
? not on Spotify: Some Local Band - Demo Tape
41 albums already on both sides
dry run, nothing was written (use --apply)
```

A `+` is an album that will be added, a `-` one that will be removed, a `!` one you have to remove by hand, and a `?` one that could not be found on the other service.

Apply the changes:

```
./twinyl.py sync --apply
./twinyl.py sync --direction both --apply
```

Options of `sync`:

| Option                | Meaning                                                              |
|-----------------------|----------------------------------------------------------------------|
| `--direction`         | `apple-to-spotify` (default), `spotify-to-apple` or `both`           |
| `--apply`             | write the changes, without it only a report is printed               |
| `--max-removals N`    | refuse to remove more than N albums in one run, default 10           |
| `--include-partial`   | count Apple Music albums with only some tracks saved                 |
| `-v`                  | log each step (put it before the subcommand: `./twinyl.py -v sync`)  |

Exit status is 0 on success, 1 on an error and 2 when the removal limit stopped the run.

### Running from cron

```
*/30 * * * * APPLE_TEAM_ID=... APPLE_KEY_ID=... APPLE_KEY_FILE=... SPOTIFY_CLIENT_ID=... /opt/twinyl/.venv/bin/python /opt/twinyl/twinyl.py sync --direction both --apply >> /var/log/twinyl.log 2>&1
```

Both services rate-limit. twinyl waits and retries on HTTP 429 and on server errors, so a short interval is safe, but the libraries rarely change faster than that.

## 📁 Files

Tokens and state live in `~/.config/twinyl`, or in the directory named by `TWINYL_DIR`. Both files are created with mode 0600.

| File          | Content                                                          |
|---------------|------------------------------------------------------------------|
| `tokens.json` | Apple user token, Spotify access and refresh tokens              |
| `state.json`  | the album pairs; delete it to start over, the next run is a first run |

## 🧪 Development

```
python3 tests/test-twinyl.py -v
```

The tests need no network and no accounts. They cover the plan, the matching, the state file, the retry logic, the request shapes sent to both services and the two sign-in flows, which run against a local loopback server with the browser replaced.

The file name of the test has a dash, so `unittest discover` does not find it. Run it directly as shown.

Bug reports and pull requests are welcome. For a matching problem, include the artist, title and UPC of the album on both services and what twinyl reported for it.

## 📝 Notices

twinyl is an independent project and is not affiliated with Apple or Spotify. Apple Music and Spotify are trademarks of their owners.

## 📄 License

Apache License 2.0, see `LICENSE`.

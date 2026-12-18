# TempChat

**Temporary rooms for chat, code, and versioned files.**

TempChat is a self-hosted workspace for short-lived collaboration. A host creates a room and shares an invite link or a six-digit code. Participants join with a nickname, then chat, share whole project folders, and compare revisions in the browser.

[Open TempChat](https://tempchat.wiaderek.xyz/) · [Run locally](#run-locally) · [Self-host](#self-host) · [Report an issue](https://github.com/WiaderekB/TempChat/issues)

![A TempChat room showing a shared project folder, a CSV file, and a syntax-highlighted Python snippet](docs/tempchat-preview.jpg)

The hosted app requires a room invite. Run your own instance to create and manage rooms.

## Features

| | What you can do |
| --- | --- |
| **Chat** | Press Enter to send and Shift+Enter for a new line. Write Markdown and drag files or folders into a message with an optional caption. Reopen active rooms from **Recent rooms** in the same browser. |
| **Links** | Web links pasted into chat become clickable and appear under **Assets → Links**. |
| **Room search** | Use the search button in the room header to find messages, links, code snippets, files, and folder paths from any room view. |
| **Files and folders** | Search paths, browse a resizable file tree, download individual files or a folder as ZIP, and preview PDFs, Markdown, CSV, and TSV. |
| **Versions** | Rename files or replace a file with a code snippet and vice versa. Edit code snippets and UTF-8 files in the browser, compare changes side by side or inline, and restore an earlier revision as a new version. |
| **Room controls** | Room owners and administrators can close rooms immediately, after a period without participants, or at a scheduled date and time. Use **Invite** to share a room with guests. Uploaders and room managers can hide a version and restore it from **Assets → Hidden uploads**. |
| **Accounts** | The main administrator adds, edits, suspends, and deletes users from **Administration → Users**. The panel issues one-time activation and password reset links. Each user gets an adjustable limit on concurrent active rooms, with a default of three. Deleting a user leaves their rooms under the main administrator. |
| **Asset deletion** | The original uploader, room owner, or main administrator can delete an asset and its versions. Removing a single file inside a folder creates a new folder version. |
| **LaTeX** | Compile a `.tex` project or LaTeX snippet to PDF with pdfLaTeX or XeLaTeX when the compiler is enabled. |

## Run locally

Requires Python 3.12 or later. The development server binds to localhost.

```sh
git clone https://github.com/WiaderekB/TempChat.git
cd TempChat
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
export ADMIN_PASSWORD="$(openssl rand -hex 24)"
printf 'Local admin password: %s\n' "$ADMIN_PASSWORD"
python3 server.py
```

Open [the local admin panel](http://localhost:3087/admin), sign in with the generated password, and create a room. Share the invite link or use the code on [the local join page](http://localhost:3087/). Use the Docker stack below to enable LaTeX compilation.

Restart the Python server after editing files in `web/`. It prepares compressed copies and calculates a new URL prefix from the file contents at startup.

## Self-host

### Docker Compose

From the repository root, set the public URL to the exact origin visitors use, including the scheme and any non-default port. For a local Docker install, use the following values.

```sh
export APP_URL=http://localhost:3087
export ADMIN_PASSWORD="$(openssl rand -hex 24)"
printf 'Admin password: %s\n' "$ADMIN_PASSWORD"
docker compose -p rooms up -d --build
```

For an ongoing deployment, keep `APP_URL` and your chosen `ADMIN_PASSWORD` in a private Compose environment file or in your deployment settings. Compose starts the app on port `3087` and a separate LaTeX worker. Keep the `rooms_data` volume and the same Compose project name when rebuilding to preserve active rooms.

### Portainer

On a Docker Standalone environment, open **Stacks → Add stack → Web editor** and paste [`portainer.yaml`](portainer.yaml). The stack builds both images from the public `main` branch. Set `APP_URL` and `ADMIN_PASSWORD` under **Environment variables**, then deploy.

You can also select **Git repository** and use `https://github.com/WiaderekB/TempChat.git`, `refs/heads/main`, and [`compose.yaml`](compose.yaml). If your Portainer environment cannot build images, run Docker Compose from a clone on the Docker host. [Portainer stack documentation](https://docs.portainer.io/user/docker/stacks/add)

### Reverse proxy

For Nginx Proxy Manager, create a **Proxy Host** for your domain. Forward HTTP to port `3087` on the Docker host, configure a certificate, and enable **Force SSL**. TempChat polls over HTTP, so WebSocket forwarding is optional. Set the following directive under **Advanced** to allow the maximum upload and its metadata.

```nginx
client_max_body_size 69m;
```

Point DNS at the proxy and use the HTTPS origin as `APP_URL`. To apply request limits per client, set `TRUSTED_PROXY` to the proxy IP or CIDR as seen by the app container and have the proxy set `X-Real-IP`. Check `/api/health` after deployment, then open `/admin` to create a room.

Forward `Accept-Encoding` and preserve the app's `Cache-Control` and `Vary` headers. Browsers can reuse versioned scripts, styles, and fonts under `/static/`. HTML, API responses, and shared files use `no-store`.

| Environment variable | Purpose |
| --- | --- |
| `ADMIN_PASSWORD` | Required admin password, 12–1,024 characters. |
| `APP_URL` | Origin used for browser requests. The Python server defaults to `http://localhost:3087`, and the Docker stacks default to `https://tempchat.wiaderek.xyz`. |
| `DATA_DIR` | SQLite data directory. The Python server uses `./data`. With Docker, `/data` is backed by the `rooms_data` volume. |
| `TEX_SOCKET` | Socket for the optional LaTeX compiler. Both Docker stacks configure it automatically. |
| `TRUSTED_PROXY` | Optional IP or CIDR of a reverse proxy trusted to report the client IP. |

## Room lifecycle and limits

Rooms expire after 24 hours without participants by default. An administrator can set a retention period from 1 to 8,760 hours or schedule a fixed closing time in their browser’s time zone. At a fixed deadline, the room closes even with participants online. Room cleanup deletes messages, files, versions, and sessions. Downloaded copies remain on participants’ devices.

| Limit | Amount |
| --- | --- |
| Upload | 64 MiB of content and up to 10,000 entries, plus up to 4 MiB of path metadata |
| Chat attachments | Up to 12 files or folders per message, sharing the upload limit |
| Room file storage | 512 MiB of unique file content |
| In-browser text editing | UTF-8 files up to 256 KiB |

Folder imports preserve empty directories when the browser exposes them through drag and drop or its directory picker.

## LaTeX and PDFs

Open the main `.tex` file or a complete LaTeX snippet in **Assets**, choose an engine, and select **Render PDF**. The compiler uses the selected folder version, including its images, bibliography, and local `.sty` or `.cls` files. The TeX Live image includes common packages such as AMS, TikZ, and `graphicx`.

In the Docker stack, the worker runs without network access, shell escape, or access to the rooms volume. Compilation is limited to 35 seconds and a 16 MiB PDF. The worker supports BibTeX for bibliographies.

Uploaded PDFs open in the browser with page controls and 25–250% zoom. Select **View PDF** on a `.tex` file when a PDF with the same base name is present in the same directory and version.

## Keyboard shortcuts

| Action | macOS | Windows / Linux |
| --- | --- | --- |
| Search the current room | `⌘K` | `Ctrl+K` |
| Send from the message composer | `⌘Enter` | `Ctrl+Enter` |
| Save the file you are editing | `⌘S` or `⌘Enter` | `Ctrl+S` or `Ctrl+Enter` |
| Close a dialog or go back from an asset preview | `Esc` | `Esc` |

Press `↓` or `↑` to move through room search results and `Enter` to open a result. Press `/` outside a text field to open room search. Use `←` and `→` to change PDF pages when the viewer has focus, or to resize the file tree when its divider has focus.

## Development

The backend uses Python and SQLite. The frontend is plain HTML, CSS, and JavaScript with vendored Markdown and PDF rendering libraries. [`server.py`](server.py) handles the HTTP API, [`assets.py`](assets.py) manages file snapshots, and [`tex_worker.py`](tex_worker.py) runs the separate LaTeX compiler.

```sh
python3 -m unittest discover -s tests -v
node --test tests/test_markdown.mjs
```

The Python tests use temporary databases. Node.js is required for the Markdown tests.

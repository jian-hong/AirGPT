# AirGPT / Netie - Privacy Notice (draft)

> **Not legal advice.** Draft for counsel review (Malaysia PDPA 2010 oriented). Not final. Counsel still has to confirm the legal entity and address, a Bahasa Malaysia version, the basis for sending data abroad, response times for access and correction requests, and the age threshold.

> **How to read this.** Each statement was checked against the AirGPT source code when this version was written. Where something could not be checked, the text says **unverified**. "The host" is the person who runs AirGPT on a PC. "Guests" are people who join that AirGPT from a phone, tablet or another computer.

## Summary

- AirGPT keeps chats, clipboard history, screenshots, files, memories and logs on the host PC in ordinary files. **Nothing is encrypted at rest.**
- In the default setup AirGPT's code has no Netie server that it sends your content to. Two optional features can contact a Netie service, but only if the host sets them up (see the table below). The bundled Netie Space app is not covered by this check.
- AirGPT can send your text and images to AI companies. That happens only after the host adds a provider key, or sets the address of a gateway or local-engine program (normally on the same PC; AirGPT does not check). Once that is done, automatic analysis of screenshots and images is **on by default**.
- **The phone tunnel is not opt-in.** If a host passcode is set, AirGPT starts a public tunnel through a free relay service every time it starts. No setting turns it off, and closing AirGPT does not stop it. The relay can technically read what passes through it.
- Pages served by AirGPT load fonts and scripts from Google, jsDelivr and unpkg. The browser of everyone who opens them contacts those companies.
- AirGPT watches the Windows clipboard and the Screenshots folders for as long as it runs. There is no pause switch.
- AirGPT has an optional keystroke recorder called Input notes. It is off until the host starts it. While it is on, it records typing in every program, passwords included.
- We cannot speak for AI providers. What they keep, or whether they train on it, is **unverified**.

## What this notice covers

AirGPT is software that runs on the host's own PC. This notice describes what the AirGPT code stores on that PC, what it sends out, and to whom. It does not cover Netie Space (installed together with AirGPT if the installer option is ticked), the netie.ai website, or the AI providers, relay services and companion programs named below. Their own notices apply.

Giving a host e-mail address and a passcode is required before any phone, LAN or tunnel access works. Everything else is optional.

## What is stored on the host PC

The `data` folder is inside the AirGPT folder (or the folder set by the AIRGPT_DATA_DIR setting). It is not encrypted.

| Data | What it holds | Where |
|------|---------------|-------|
| Chats and messages | Message text, file names, time, who sent it (device name and IP address), AI replies and AI analysis of images | `data/clipdrop.db` |
| Clipboard history | Every text or image you copy while AirGPT runs. Password managers are not excluded | `data/clipdrop.db`, `data/files` |
| Screenshots, images and files | Images from the Screenshots folders, clipboard images, files sent or dropped in chat, thumbnails | `data/files`, `data/thumbs` |
| AI notes and summaries | AI analysis of screenshots saved as notes; a daily summary kept as the latest copy plus the newest 20 snapshots | `data/vault`, `data/autosave` |
| Memories | Short question and answer gists that AirGPT chooses to keep (things you ask it to remember, facts about you, decisions) and anything you add. They can be put back into later AI prompts | `data/memory`, `data/vault` |
| Knowledge spaces | Documents you ingest: byte-for-byte copies, extracted text and a search index | `data/rag` |
| Idea-to-Paper runs | The idea text, drafts, generated code and the files packaged from them | `data/research` |
| Keystroke notes | Only if the Input notes recorder was used | `data/input_notes` |
| Guest records | IP address (or the address a relay reports), device name, browser identifier, display name, how they joined, last seen, which chats they use | `data/clipdrop.db` |
| Host e-mail and passcode | The e-mail entered when the passcode is set (not verified). AirGPT does not send it to Netie, but a guest who joins with the passcode is shown it in the join response, and any joined guest can read the licence e-mail (which falls back to the shared Netie account e-mail) from the licence status page. The passcode is stored as a salted hash | `data/workspace.json` |
| Sign-in credentials | Login tokens (30 days), join codes (48 hours), share links (7 days), access settings, all in plain text | `data/*.json` |
| Netie account file | E-mail and session token, if you link or log in. Shared with Netie Space. What Space does with it is unverified | `%LOCALAPPDATA%\Netie\account.json` |
| Licence | E-mail, licence key, activation time | `data/license.json` |
| API keys | Provider keys you enter, in plain text. A copy goes to OpenVault if it is running (by default on this PC) | `env.local` in the AirGPT folder |
| Network record | This PC's local IP addresses and LAN address, rewritten when the network changes | `data/network.json` |
| Waitlist sign-ups | E-mail address and note | `data/waitlist.json` |
| Audit log | One line per event: time, action, IP address, user label, up to 500 characters of detail (for example paths or a waitlist e-mail), model, token count. These are not hashes. Only AI tool-call lines carry hashes | `data/audit.jsonl` |
| Usage and crash records | Model, token count, cost, user label and IP address; error messages and stack traces that can include file paths on the PC; keyword counts from OpenIDE prompts, plus the last 80 of those prompts with a 160-character preview each | `data/usage`, `data/crash.log`, `data/prompt_trends.json` |

## What leaves the PC

"Can you turn it off today?" means a switch that exists in the code now. Where there is none, the table says **no switch**. Only the Resend row and the licence and account row involve a Netie-run service.

| Who | What is sent | When | On by default? | Can you turn it off today? |
|-----|--------------|------|----------------|----------------------------|
| AI providers: Anthropic, OpenAI, Groq, Google (Gemini), OpenRouter, DeepSeek, SEA-LION | Your question; up to about 12,000 characters of earlier messages from the same chat; saved memories and notes found by keyword; text from linked pages and web results; results of tools the AI called; for images, the image resized to 1280 px | Whenever AI is used: chat questions, automatic image analysis, Idea-to-Paper | Nothing is sent until a key (or gateway) exists. After that, yes, and automatic image analysis is on | Remove the key by editing `env.local` (Settings cannot blank a key). The Manual/AI switch and the Auto-analyze setting stop automatic image analysis only. `AIRGPT_CHAT_TOOLS=0` stops tool results being sent. AI lockdown (Hub page, host only) refuses all new AI calls |
| Gateway and local-engine programs, normally on the same PC but at whatever address `env.local` holds (AirGPT does not check it is this PC): OpenVault (port 5000), OpenFree or OmniRoute (20128), Ollama, vLLM, SGLang, Colibri, Cortex (8010) | Prompts. OpenVault also gets a copy of provider keys you save in Settings. Cortex gets log lines and screening text | On every AI request AirGPT tries local engines first (if their URLs are set), then OpenVault, then the cloud providers, if they answer | Yes, if they are running. What they send onward is **unverified** | Do not run them, or clear their URLs in `env.local` |
| DuckDuckGo | Search words: the first 160 characters of your message, or a phrase the AI picked | When a message has words like search, look up, verify, who is, website, fetch or research, or a link; when the web option is used; or when the AI calls its web tool | Yes | **No switch** |
| Websites you link | The host PC fetches up to 3 links per message (up to 400 KB each). The site sees the host's IP address and the link | Whenever a message contains a link. Also when you ask AirGPT to ingest a link, and when Idea-to-Paper checks citations (doi.org, arxiv.org or the cited address) | Yes | **No switch** |
| Google and Cloudflare connectivity check | A plain request to google.com and cloudflare.com, nothing from your content. They see the PC's IP address | When an AirGPT page asks for status and the last check is over 20 seconds old, and no tunnel is healthy | Yes | **No switch** |
| Tunnel relays: Cloudflare (trycloudflare.com), localhost.run, localtunnel (loca.lt), serveo.net | Everything guests send and receive through the tunnel; the relay also sees guests' IP addresses | Every start, once a passcode exists. The helper programs can keep running after AirGPT closes | Yes | **No switch** (see The phone link) |
| GitHub and the npm registry | A download of cloudflared.exe from GitHub if it is missing, with no integrity check; a download of the localtunnel package from npm if that relay is tried | First tunnel start on a PC without the file | Yes | **No switch** |
| Google Fonts, jsDelivr, unpkg | The visitor's IP address and browser details. Pages: main app (fonts, editor, math, markdown, diagrams), admin (fonts), phone transfer page (PeerJS library from unpkg) | Every time a browser opens the page, host or guest | Yes | **No switch** (the files are not bundled) |
| PeerJS cloud (0.peerjs.com) with Google STUN and PeerJS TURN servers | Room code and connection set-up data. If no direct route exists, photos may pass through PeerJS relay servers. WebRTC encrypts them by design (not tested here) | When the phone transfer page (p2p) is used | Yes, on that page | **No switch** |
| Resend (api.resend.com) | The waitlist e-mail and note; an alert after 10 failed sign-ins from one address (path, time, address). Both go to a Netie mailbox by default | Only if a Resend key is in `env.local`. AirGPT does not ship one | No | Leave the key out |
| Netie licence and account server (address from AIRGPT_API_BASE, NETIE_ID_API or NETIE_LICENSE_API) | Licence key and e-mail on activation and on every start for Business installs; e-mail and password at login; a version check when a page loads | Only if one of those addresses is set. None is set by default | No | Leave the setting empty |
| GitHub sign-in | The device login request. The token is saved in `env.local` in plain text | Only if GITHUB_CLIENT_ID is set and the host starts it | No | Do not start it. The Disconnect button does not remove the token from `env.local` |
| Hugging Face | A request for the list of trending models (nothing from your chats); model downloads that Install starts | When the Marketplace page is opened (cached for 1 hour); when Install is pressed | List: yes, on that page. Downloads: only when started | Do not open the page or press Install. **No switch** stops a joined guest from starting a download |
| PyPI and the npm registry | The host PC runs `pip install -U` and `npm install -g` for Marketplace items (for example python-pptx, python-docx, repomix) and optimizer packages (for example llama-cpp-python, vllm). The registries see the package names and the host's IP address | When Install is pressed in the Marketplace, or an optimizer install is started with dry run off | No | Do not press Install. **No switch** stops a joined guest from triggering an install: these routes are not host-only |
| LTX video API (api.ltx.video) | Your video prompt | Only if an LTX key is set | No | Leave the key out |
| Cursor (OpenIDE agent backend) | Your prompts to the coding agent. What else the Cursor SDK sends, such as the content of files it reads, is **unverified**. In cloud mode the workspace's git remote (origin) address is passed to Cursor as the repository | Only if the host picks the Cursor backend, installs the optional `cursor-sdk` package and sets a Cursor key in `env.local` | No | Leave the key out |

More about AI use:

- Typed AI questions go to whichever provider answers them. Images go to Google (Gemini) or OpenRouter only. OpenRouter passes them on to the model it picks (Gemini or GPT-4o mini in the current code).
- While automatic analysis is on, images sent in chat or dropped, by the host or by any guest, are analysed using the host's key, unless the sender marks them no-AI. Guests are not asked.
- Chat tools are **on by default**. Setting `AIRGPT_CHAT_TOOLS=0` in `env.local` (or in the environment) turns them off. The AI may call a fixed list of tools: search and add memories, read vault notes, search the knowledge spaces, read or search files in a workspace folder if the host opened one, git status and diff, web search, session summaries, Cortex lookups, and observe the desktop (window titles and foreground app; the screenshot part is cut off by the length limit). Tool results, cut to 6,000 characters each, go back to the provider. Tool results are not masked. Tools are offered only on the chat route used for OpenAI, Groq, OpenRouter, SEA-LION, DeepSeek, OpenVault and local engines, not on the Anthropic or Google routes. The code does not check who is asking, so tools also run for a guest's chat: a guest's question can lead the AI to read files in the workspace folder, vault notes, memories or desktop information on the host PC and send them to the provider.
- Before text goes to a cloud provider, AirGPT masks e-mail addresses, phone numbers, Malaysian IC numbers, Singapore NRIC numbers, IPv4 addresses, card numbers and key-like strings. It does not mask names, addresses or images. This is best effort. It is skipped for local engines, and OpenFree/OmniRoute counts as a local engine even though it is a gateway to online services (unverified).
- Idea-to-Paper sends the idea text and generated drafts and code to Google (Gemini), Groq, OpenRouter, or through OpenVault or Cortex at the addresses set in `env.local` (normally the same PC), and runs the generated code on the host PC.
- Local engines (Ollama, vLLM, SGLang, Colibri) keep prompts on whichever machine their address in `env.local` points to. AirGPT does not check that this is the same PC, and it does not mask text sent to them.

## The phone link: LAN and tunnel

- AirGPT listens on all network interfaces of the host PC, port 8765, over plain **http**. That traffic is not encrypted, so others on the same network may be able to read what passes between a guest and the host.
- On every start AirGPT tries to add Windows Firewall rules that allow port 8765 inbound and outbound on private, public and domain networks. If the rules exist or were added, it then switches every connected Wi-Fi or Ethernet network to Private, public Wi-Fi included. Windows normally allows these changes only with administrator rights; without them they fail, the networks are left as they were, and Windows may block other devices. AirGPT also announces itself on the local network as `airgpt.local`. There is no switch for any of these.
- Until a host passcode is set, devices other than the host PC are refused, apart from a few status pages. Turning the passcode requirement off later opens access again.
- If a passcode is set, then at every start AirGPT looks for a public https link through four free relay services in this order: Cloudflare quick tunnel, localhost.run, localtunnel, serveo.net. It keeps the first one that works, checks it every 15 seconds, restarts it when it fails, and keeps retrying (after 1, 2, 4 minutes and so on, up to 15 minutes) when none works.
- **There is no setting that turns the tunnel off, and closing AirGPT does not stop it.** The relay helper programs (cloudflared, ssh, node) are separate processes. Nothing in AirGPT ends them when AirGPT exits, and on Windows child programs normally keep running after their parent exits. At the next start AirGPT stops leftover `cloudflared.exe` only; leftover ssh or node helpers are not cleaned up. To stop a tunnel, end those programs in Task Manager. If the passcode is set while AirGPT is running, the tunnel starts after the next restart, after "Restart tunnel", or after a network change.
- These relay services end the https connection on their own servers and pass the data on to your PC. So the relay can technically read messages, files and the passcode a guest types. AirGPT adds no end-to-end encryption on top. That is how this kind of service works. Each provider's own terms were **not checked**.
- Anyone who has the tunnel link can reach the sign-in page. Chat needs the passcode, unless the host turned the passcode requirement off.
- The two ssh relays (localhost.run and serveo.net) are started with host-key checking switched off, so AirGPT does not verify that it is talking to the real relay server.
- Through a tunnel, AirGPT records a guest's address as whatever the relay reports, or as "tunnel-peer" when it has none.

## Keystroke notes (Input notes)

- This is a recorder inside AirGPT. It is **off** until the host presses the Notes button. It does not start by itself.
- While it is on, and if the pynput component is present (it is part of the Windows build), AirGPT listens to the keyboard across the whole PC, in every program, not only AirGPT. It records letters, digits and symbols, space, enter, backspace (as a deletion) and tab. It does not skip password boxes. The AirGPT page also records what is typed in its own window.
- Nothing is written to disk until the host presses stop. Then the text is saved as two plain files, `notes_<date>.md` and `notes_<date>.json`, in `data/input_notes` in the AirGPT folder. It is kept in memory until then.
- AirGPT does not send these notes anywhere by itself. If the host later asks the AI about them, they travel like any other text.
- Only the host PC can start, stop or read the recorder. Guests are blocked.

## Installer keyboard options

- The installer offers two ticks: "Let the Copilot key open AirGPT" (off by default) and "Enable Win+Alt+Space to open AirGPT Quick" (on by default). The installer can also start AirGPT when you sign in to Windows (on by default).
- Ticking the keyboard options only writes values in the Windows registry under `HKCU\Software\Netie\AirGPT`. Nothing in the AirGPT code reads those values, and AirGPT installs no shortcut hook, so these two options do nothing yet. Whether Netie Space or another bundled helper reads them is **unverified**.
- The only code in AirGPT that listens to the keyboard is the Input notes recorder above.

## Why we use data

- To run the features the host uses: chat, clipboard and screenshot capture, file drop, memory and search.
- To answer AI requests with the providers the host chose.
- To let guests join, and to keep devices out until a passcode is set.
- To give the host a local record: audit log, usage records, crash log.
- To run optional features the host sets up: licence check, waitlist e-mail, GitHub sign-in, video, Idea-to-Paper.
- To answer a request you send us.

No analytics, advertising or tracking code was found in AirGPT (checked by searching the code). AirGPT's code contains no model training.

## Keeping and deleting data

- **There is no automatic retention period.** AirGPT does not delete chats, files, clipboard history, screenshots, memories or logs on a timer. They stay until someone deletes them.
- Housekeeping that does remove or shorten things: the audit log is cut to its newest half when it passes 50 MB; the crash log rolls over at 2 MB and keeps one older copy; only the newest 20 summary snapshots are kept; login tokens, join codes and share links stop working after 30 days, 48 hours and 7 days; memories older than 14 days are shortened when an AI agent runs in idle mode, and the host can ask AirGPT to delete old memories (no button found for this).
- **What the host can delete in the app today:** a single message; a whole chat; "Clear all history", which removes every message and the stored files and thumbnails. Signing out of the Netie account clears the session token but keeps the e-mail in the account file.
- **What needs manual deletion.** Those in-app deletions do not remove AI notes in `data/vault`, memories, summary snapshots, the audit and usage logs, guest records, waitlist entries, keystroke notes, knowledge spaces, tokens, `env.local` or the Netie account file. To remove everything, close AirGPT and delete the `data` folder, `env.local` and `%LOCALAPPDATA%\Netie\account.json`. Copies in OpenVault, backups and exports are separate.
- The installer script has no step that removes the `data` folder, so uninstalling is expected to leave it behind.

## Security limits

- Data files are not encrypted: the database, JSON files, notes, images and logs. Anyone who can read the PC user's files, a backup or an export can read them.
- The passcode is stored as a salted hash. Tokens, join codes, share links, API keys, the licence key and account tokens are stored in plain text.
- "Export all" (host only) makes a zip of the whole `data` folder plus `env.local`, which holds your API keys in plain text. Treat it like a password file.
- LAN traffic is not encrypted (plain http). Masking of personal data before cloud calls is best effort, not a guarantee.

## Guests and other people's data

- A guest's messages, files and images are stored on the host's PC. The host can read them. With automatic analysis on, a guest's images, and a guest's questions to the AI, can be sent to the host's AI providers using the host's key, without asking the guest.
- AirGPT records each guest's IP address, device name, browser identifier and activity for the host. A guest who joins with the host passcode is shown the host's e-mail address in the join response. Joining by join code or QR does not show it, but any joined guest can still read the licence e-mail (the Netie account e-mail if no licence e-mail is set) from the licence status page.
- Tools run for guests too (see More about AI use), so a guest's question can lead the AI to read host files, vault notes and desktop information and send them to the provider.
- A joined guest can also trigger some host-side actions that send data out or install software, because those routes are not host-only: Marketplace and optimizer installs (PyPI, npm, Hugging Face downloads) and Idea-to-Paper runs (AI provider calls, and generated code run on the host PC).
- If you are a guest, assume the host can see and keep everything you send. Ask the host first. If you are a host, tell guests what AirGPT stores and where it can send it before you invite them.

## Sending data abroad

- AirGPT's own code has no Netie server that receives your content in the default setup.
- AI providers, relay services, content networks and the e-mail service are run by companies whose servers may be outside Malaysia. From general knowledge, not from the code: Anthropic, OpenAI, Groq, Google, OpenRouter, Cloudflare, GitHub, npm and Resend are US companies; DeepSeek is based in China; SEA-LION is run from Singapore. Where each one actually processes or stores data is **unverified**. For localhost.run, localtunnel, serveo.net and PeerJS even the company is **unverified**.
- The host chooses which AI providers get data, because the keys are the host's. Counsel must decide the legal basis for sending data abroad.

## Children and eligibility

- AirGPT is for people aged 18 or older. The app asks the host to confirm this on first run. It is a tick-box: AirGPT does not check age, does not ask for ID and does not record a date of birth.
- Guests are not asked. The host decides who joins.

## AI providers and training

- AirGPT does not upload your content to Netie by default, and it has no training code, so AirGPT gives Netie nothing to train on.
- We cannot promise anything for the companies that receive prompts. Whether Anthropic, OpenAI, Groq, Google, OpenRouter, DeepSeek, SEA-LION or the services behind a gateway store or train on what you send depends on their terms and on your account type with them. That is **unverified** here. Check each provider's terms before adding a key.

## Access, correction and deletion

- Most of your data exists only on the host PC. Netie cannot see it. The host is the person who can find, correct and delete it, using the steps in "Keeping and deleting data". If you are a guest, ask the host.
- For data that Netie receives (a waitlist e-mail, licence or account details, messages you send us), use the Contact page: `legal/contact.md`, shown in AirGPT as the Contact page, or [https://netie.ai/contact/](https://netie.ai/contact/). Say what you want: access, correction, deletion or a complaint.
- Ways to limit processing today: Manual/AI switch (automatic image analysis), AI lockdown, removing provider keys, setting `AIRGPT_CHAT_TOOLS=0`, not running gateway programs, not using the Input notes recorder, leaving licence, e-mail and GitHub settings empty. There is no way to turn off clipboard capture, screenshot capture, the tunnel, web search, link fetching or browser CDN loading.

## Changes to this notice

When this notice changes, `legal/VERSION` changes and the app asks the host to accept the new version.

## Contact

See `legal/contact.md` (the Contact page in AirGPT) or [https://netie.ai/contact/](https://netie.ai/contact/).

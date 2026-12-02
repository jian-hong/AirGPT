# Privacy summary (installer)

> **Not legal advice.** Draft for counsel review. The full notice is `legal/privacy.md`, shown in AirGPT as the Privacy page.

- Your chats, clipboard history, screenshots and files are saved on this PC in plain files (the `data` folder). Nothing is encrypted at rest.
- AirGPT watches your clipboard and Screenshots folders for as long as it runs. There is no pause switch.
- In the default setup AirGPT's code has no Netie server that it sends your content to.
- If you add an AI provider key, your text is sent to that provider, and screenshots and images are analysed automatically unless you switch that off. We cannot say what providers keep or train on (unverified).
- AirGPT pages load fonts and scripts from Google, jsDelivr and unpkg. The phone photo-transfer page uses a public PeerJS server.
- The phone tunnel is not optional. Once you set a passcode, AirGPT starts a public tunnel through a free relay service every time it starts. There is no off switch, and closing AirGPT does not stop it. The relay can technically read what passes through it.
- Chat tools are on by default. They can let the AI read files in a workspace folder, notes and window titles and send them to your provider, also on a guest's question. Setting AIRGPT_CHAT_TOOLS=0 turns them off.
- The optional Input notes recorder logs everything you type, in every program, while it is on. It is off until you start it.
- The installer's Copilot-key and Win+Alt+Space options only write registry flags. Nothing in AirGPT reads them yet.
- AirGPT can install Netie Space together. Both can share an account file on this PC. What Space does with it is unverified.
- You must be 18 or older to use AirGPT.

Contact: [https://netie.ai/contact/](https://netie.ai/contact/)

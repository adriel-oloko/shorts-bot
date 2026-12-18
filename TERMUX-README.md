# Shorts bot on an Android phone (Termux)

This document gives the setup procedure for one operator. The bot posts YouTube Shorts from one folder of clips. The operator uses their own Google account and their own channels.

Read each step. Do the steps in sequence.

## 1. You need

- An Android phone with Internet access.
- The Termux application.
- The shorts-bot folder.
- A Google account. The account owns the channel.
- One or more short video clips (.mp4).
- A file with leads.

## 2. Install Termux

1. Get Termux from F-Droid: https://f-droid.org/packages/com.termux/
2. Alternative: get Termux from GitHub: https://github.com/termux/termux-app/releases
3. Do not use the Google Play version. Google Play does not update it.
4. Open Termux.

## 3. Install the programs

Type these commands in Termux, one at a time. Press Enter after each command.

    pkg update
    pkg upgrade
    pkg install python python-pip ffmpeg fontconfig
    pip install requests
    pip install yt-dlp

The yt-dlp program is optional. You need it only for the Leads scraper.

Note: The ffmpeg package contains the text filter (drawtext). The bot uses drawtext for the onscreen text. The fontconfig package contains the bold font.

## 4. Copy the bot to the phone

1. Type `termux-setup-storage`. Accept the permission question.
2. Copy the shorts-bot folder to the shared storage of the phone. The folder can come from a ZIP file or from a chat application.
3. Copy the folder into the Termux home directory. Type:

    cp -r /sdcard/Download/shorts-bot ~/shorts-bot
    cd ~/shorts-bot

4. Delete the private files of the other person, if they are in the folder. The private files are accounts.json, config.json, cloud-console-json/, state/, videos/*.mp4, videos/*.json and captions.jsonl.

CAUTION: accounts.json and the files in cloud-console-json/ contain the tokens and the secrets of the other person. Do not use the channels of the other person. Make your own Google client (step 7).

## 5. Start the console

1. Go to the bot folder. Type: `cd ~/shorts-bot`
2. Start the server. Type: `python3 server.py`
3. Open Chrome. Go to http://127.0.0.1:8787
4. Alternative: type `termux-open-url http://127.0.0.1:8787` in a second Termux session.
5. Keep the Termux window open. The server stops when Termux closes.

Note: Use Chrome. Do not use the browser window inside a chat application.

## 6. Keep Android from closing Termux

1. Type `termux-wake-lock`. Termux keeps the CPU on.
2. Open the phone Settings. Go to Apps > Termux > Battery. Select Unrestricted.

## 7. Make the Google client (one for each channel)

Do these steps in Chrome. Sign in with the Google account that owns the channel.

1. Go to https://console.cloud.google.com
2. Make a new project. Give it a name.
3. Enable the API. Go to APIs & Services > Library. Find "YouTube Data API v3". Press Enable.
4. Configure the consent screen. Go to https://console.cloud.google.com/auth/overview. Select External. Add your Gmail address as a test user. Add these scopes: youtube.upload, youtube.readonly, youtube.force-ssl.
5. Make the client. Go to https://console.cloud.google.com/auth/clients. Press Create client. Select Desktop app. Press Create.
6. Copy the Client ID and the Client secret.

Then make the client JSON file in Termux. Type:

    mkdir -p ~/shorts-bot/cloud-console-json
    cd ~/shorts-bot
    python3 make_client_secret.py --name mine --out cloud-console-json/mine.json

The script asks for the Client ID. Paste the Client ID. Press Enter. The script asks for the Client secret. Paste the Client secret. Press Enter. The script does not show the secret on the screen. It writes the file with mode 600.

Notes:

- Use one Google Cloud project for each channel. Each project can upload 100 videos in one day.
- If the application is in Testing status, Google stops the token after 7 days. To prevent this, publish the application. Go to Audience > Publish app. The "unverified application" warning is normal.
- If the channel is a brand account, you must use an External client. Add your Gmail address as a test user.

## 8. Add a channel to the console

1. Look at the left part of the console. Tap the dropdown. It shows the Google account name and the channel name.
2. Find the box "Google console JSON". Press UPLOAD CONFIG.JSON.
3. Select the file mine.json.
4. Make sure that the message shows "Saved mine.json" and the project ID.
5. Press ADD CHANNEL. A new page opens in Chrome.
6. Select the client JSON file. Keep the label (chan1) and the project ID.
7. Type your Gmail address in the email field. The console uses the email to group the channels.
8. Press CONTINUE WITH GOOGLE. Do the Google sign-in. If Google shows a list, select the channel.
9. The page shows "Added chan1 · <channel name>". Press Back to console.
10. Reload the console page. The new channel is in the channel list.

Note: The page uses the local port 8765 for the sign-in. Do not close Termux during the sign-in. The sign-in stops after 300 seconds without an answer.

## 9. Add clips and leads

Clips:

- Press UPLOAD VIDEO on the console. Select an .mp4 file.
- Alternative: copy .mp4 files to ~/shorts-bot/videos/
- The best format for Shorts is vertical, 1080 x 1920, and 3 minutes or less.

Leads:

- Paste a YouTube video link in "Video link". Press SCRAPE. The bot reads the comments of the video and makes a lead file.
- Alternative: make a file with the name leads.txt. Write one lead on each line, in this format:

      USERNAME,CHANNEL_NAME,CHANNEL_ID

  The CHANNEL_ID has 24 characters and starts with UC. The console cannot tag a lead without a valid CHANNEL_ID.

## 10. Post

1. Select a clip.
2. Select the username file and the username.
3. Type the Telegram username. The console saves it to config.json.
4. Press POST.
5. To post all leads of the file, set the check box "All leads" and press POST.
6. To stop a batch, press STOP. The batch stops after the current lead.

## 11. Temperature of the phone

Each post encodes the clip again. The encoder uses all CPU cores for one or two minutes.

- Do one post at a time during normal use. The phone becomes warm, not hot.
- Do a batch with 20 leads or less at one time.
- Do not charge the phone during a batch.
- Set the phone on a hard surface that is open to the air. Turn the screen off.

## 12. Stop the server

1. Go to the Termux window.
2. Press Ctrl+C.
3. To start the server again, type: `cd ~/shorts-bot && python3 server.py`

If you copy new .py files into the folder, stop the server and start it again. The server reads ui/*.html at each reload of the page, but it does not read the .py files again.

## 13. Problems and solutions

The page shows `{"error": "not found"}` on /add-channel.
The server runs an older copy of server.py. Press Ctrl+C in Termux. Start the server again.

The page shows "port 8765 is already in use".
The port is in use. Close the other sign-in tab. Wait for the timeout (300 seconds). Try again.

The page shows "an add-channel consent is already running".
Finish the sign-in in the open tab. Or wait for the timeout (300 seconds).

The page shows "timed out waiting for the OAuth redirect".
The sign-in was not complete in 300 seconds. Press CONTINUE WITH GOOGLE again. Do the sign-in before the timeout.

Google shows the error "client_user_mismatch".
The client is a Personal-mode client and the channel is a brand account. Make an External client (step 7).

Google stops the token after 7 days.
The application is in Testing status. Publish the application (step 7).

The console shows "no bold font found for onscreen text".
Type: `pkg install fontconfig`

The new channel is not in the channel list.
Reload the page in Chrome. Make sure that the Termux window shows no error. Start the server from ~/shorts-bot.

Termux shows "python3: command not found".
Type: `pkg install python python-pip`

Termux shows "No such file or directory" for /sdcard/Download/shorts-bot.
Type `termux-setup-storage` again. Accept the permission. Look for the folder in /sdcard/Download or in /sdcard/Documents.

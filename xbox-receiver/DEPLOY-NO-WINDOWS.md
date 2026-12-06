# Deploying and building without a Windows PC

Everything can be done from the Mac + a browser:

- **Build** the UWP package on a free GitHub Actions Windows runner.
- **Install** it on the Xbox from Safari/Chrome via the Xbox Device Portal.
- **Publish** to Retail Mode later by uploading the Store artifact to Partner Center.

No Visual Studio, Windows VM, or Windows machine is required.

## 1. Build with GitHub Actions

The workflow is [`.github/workflows/xbox-receiver.yml`](../.github/workflows/xbox-receiver.yml).
It runs on `windows-2022`, which includes the UWP workload and Windows SDK 19041.

1. Push this repository to GitHub (private repositories get free Actions minutes).
2. Open **Actions → Build Xbox receiver → Run workflow**.
3. Wait for the two matrix jobs:
   - `xbox-receiver-sideload` — signed `.msix` + `.cer` for Developer Mode.
   - `xbox-receiver-store-upload` — `.msixupload` for Partner Center.
4. Download the artifact `.zip` from the run summary.

Each run generates a fresh self-signed development certificate. The `.cer` in the
artifact must be installed on the console before the `.msix`.

## 2. Activate Developer Mode without Windows

1. On the Xbox, install **Dev Home** from the Microsoft Store (Retail Mode).
2. Follow the free Microsoft developer registration flow.
3. The console restarts in Developer Mode and Dev Home shows:
   - the console **IP address**
   - a **pairing code**

This does not require a Windows PC.

## 3. Install from the Mac browser

1. Connect the Mac and Xbox to the same LAN.
2. Open `https://<XBOX-IP>:11443` in Safari/Chrome.
3. Enter the pairing code shown by Dev Home.
4. Go to **Certificates → Add** and upload
   `XboxAutoRadio_TemporaryKey.cer` from the sideload artifact.
5. Go to **Apps → Add** and upload the `.msix` from the same artifact
   (or `.appxbundle` if present).
6. Launch **GTA Auto Radio** from the Xbox Dev Mode apps list.

If the certificate step is skipped, package installation fails with a signature/trust
error. Reinstall the new `.cer` after each CI run, because every run creates a new
certificate.

## 4. Test music playback in Developer Mode

1. Note the console IP shown by GTA Auto Radio.
2. On the Mac:
   ```bash
   .venv/bin/python -m copilot.main --xbox-ip <XBOX-IP> --source blackhole --no-vision --interactive
   # type: play
   ```
3. Confirm audio, then launch GTA 6 and verify playback survives backgrounding.

## 5. Retail Mode (Store submission)

Developer Mode is for testing only. Retail Mode runs Store-published packages.

1. Reserve the app name in **Microsoft Partner Center** from the Mac browser.
2. Replace the manifest `Identity` with Partner Center's product identity.
3. Download the `xbox-receiver-store-upload` artifact and upload its `.msixupload`
   under **Packages**.
4. Submit for certification, then install from the Store on the Xbox in Retail Mode.

Partner Center re-signs the store package; the CI development certificate is only for
sideloading.

## Alternatives

| Option | Verdict |
|--------|---------|
| GitHub Actions `windows-2022` | **Recommended.** Free, reproducible, exposes C# compile errors. |
| Azure Pipelines `windows-latest` | Equivalent, also free for public/small private repos. |
| Windows 11 ARM VM (UTM/Parallels) | Works but heavy; VS + UWP tooling install is large and slow. |
| Wine + MSBuild on macOS | Not viable: UWP XAML/.NET Native tooling is Windows-only. |
| `dotnet build` on macOS | Not viable: no UWP XAML compiler or Windows reference assemblies. |
| Nixbox | C++ UWP without XAML only; does not support this C#/XAML project. |
| Xbox Device Portal REST API | Optional; the browser UI is enough and avoids extra tooling. |

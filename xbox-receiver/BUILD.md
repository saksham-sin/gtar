# Xbox Receiver (UWP) — Build & Partner Center Packaging

This is a **Windows-only local build**. The project targets **UWP `uap10.0.19041`,
x64** for Xbox Series S. It cannot be built on macOS: MSBuild's
`Microsoft.Windows.UI.Xaml.CSharp.targets` and the UWP reference assemblies ship with
Visual Studio on Windows.

> **No Windows machine?** Build on the free GitHub Actions Windows runner and install
> from the Mac browser via Xbox Device Portal:
> [`DEPLOY-NO-WINDOWS.md`](DEPLOY-NO-WINDOWS.md).

## Prerequisites

- Windows 10/11 with **Visual Studio 2022** (17.x) installed.
- Visual Studio workload **Universal Windows Platform development**.
- **Windows 10 SDK 10.0.19041.0** (or newer SDK with the 19041 reference assemblies).
- An Xbox Series S with **Developer Mode** enabled for sideload testing, or a reserved
  app identity in **Microsoft Partner Center** for Store/Retail Mode distribution.
- Optional: a test signing certificate (below) for producing a signed `.msixupload`.

> Retail Mode cannot run arbitrary sideloaded UWP apps. For Retail Mode, publish through
> Partner Center (or use the Xbox Developer Mode sandbox for private testing).

## 1. Generate a test certificate (once)

The manifest Publisher is `CN=GTAAutoRadioDev`. Create a matching self-signed cert in an
elevated **Developer PowerShell**:

```powershell
$password = ConvertTo-SecureString -String "gta-auto-radio" -Force -AsPlainText
$cert = New-SelfSignedCertificate `
  -Type Custom `
  -Subject "CN=GTAAutoRadioDev" `
  -KeyUsage DigitalSignature `
  -FriendlyName "GTA Auto Radio dev" `
  -CertStoreLocation "Cert:\CurrentUser\My" `
  -TextExtension @("2.5.29.37={text}1.3.6.1.5.5.7.3.3")
Export-PfxCertificate -Cert $cert -FilePath .\XboxAutoRadio_TemporaryKey.pfx -Password $password
```

`XboxAutoRadio.csproj` automatically enables package signing when it finds
`XboxAutoRadio_TemporaryKey.pfx` next to the project.

## 2. Build the `.msixupload` for Partner Center

Run from `xbox-receiver/` in **Developer PowerShell for VS 2022**:

```powershell
msbuild .\XboxAutoRadio.csproj `
  /restore `
  /p:Configuration=Release `
  /p:Platform=x64 `
  /p:TargetPlatformVersion=10.0.19041.0 `
  /p:UapAppxPackageBuildMode=StoreUpload `
  /p:AppxBundle=Never `
  /p:AppxPackageDir="$PWD\AppPackages\" `
  /p:AppxPackageSigningEnabled=true `
  /p:PackageCertificateKeyFile="XboxAutoRadio_TemporaryKey.pfx" `
  /p:PackageCertificatePassword="gta-auto-radio"
```

If `msbuild` is not on `PATH`, use the absolute VS path:

```powershell
& "C:\Program Files\Microsoft Visual Studio\2022\Community\MSBuild\Current\Bin\MSBuild.exe" `
  .\XboxAutoRadio.csproj `
  /restore /p:Configuration=Release /p:Platform=x64 `
  /p:TargetPlatformVersion=10.0.19041.0 `
  /p:UapAppxPackageBuildMode=StoreUpload /p:AppxBundle=Never `
  /p:AppxPackageDir="$PWD\AppPackages\" `
  /p:AppxPackageSigningEnabled=true `
  /p:PackageCertificateKeyFile="XboxAutoRadio_TemporaryKey.pfx" `
  /p:PackageCertificatePassword="gta-auto-radio"
```

Find the upload artifact:

```powershell
Get-ChildItem .\AppPackages -Recurse -Filter *.msixupload
```

Typical output:

```text
xbox-receiver\AppPackages\XboxAutoRadio_1.0.0.0_x64_StoreUpload\XboxAutoRadio_1.0.0.0_x64.msixupload
```

Upload that file in Partner Center → **Packages**. Partner Center re-signs the package
with the Store certificate; the local test cert is only used to produce the upload.

### Associate with the Store identity before publishing

For a real submission, replace the manifest identity with the values from Partner Center →
**Product identity**:

```xml
<Identity Name="<Store product ID>" Publisher="CN=<Partner Center publisher>" Version="1.0.0.0" />
```

Keep the same certificate subject as the publisher, or pass the Partner Center certificate
via `PackageCertificateKeyFile`/`PackageCertificatePassword` instead of the test cert.

## 3. Sideload on Xbox (Developer Mode)

No Windows PC is needed for this step; see [`DEPLOY-NO-WINDOWS.md`](DEPLOY-NO-WINDOWS.md).

1. Enable **Developer Mode** on the Xbox (Dev Home app).
2. Open `https://<XBOX-IP>:11443` from any browser, upload the `.cer` under
   **Certificates**, then upload the `.msix` under **Apps**.
3. Launch **GTA Auto Radio**, note the console IP shown on screen.
4. On the Mac, run `mac-copilot` with `--xbox-ip <that IP>`.

## 4. Verify capabilities

`Package.appxmanifest` declares:

```xml
<Capability Name="internetClient" />
<Capability Name="privateNetworkClientServer" />
<uap3:Capability Name="backgroundMediaPlayback" />
```

`privateNetworkClientServer` is required to accept LAN connections; `backgroundMediaPlayback`
is what keeps `MediaPlayer` alive under the Xbox Background Audio Mixer while GTA 6 is in the
foreground. Both must remain in the manifest or the receiver will stop when it loses focus.

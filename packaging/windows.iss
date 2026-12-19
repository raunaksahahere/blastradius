; Inno Setup script, run by build.sh.
[Setup]
AppId={{6B0E3C0B-6C39-4B8E-9C0F-2F6B7C1F5A94}
AppName=blastradius
AppVersion={#Version}
AppPublisher=raunaksahahere
AppPublisherURL=https://github.com/raunaksahahere/blastradius
DefaultDirName={autopf}\blastradius
DisableProgramGroupPage=yes
LicenseFile=..\LICENSE
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
ChangesEnvironment=yes
OutputDir=..\dist
OutputBaseFilename=blastradius-{#Version}-windows-x64-setup
UninstallDisplayIcon={app}\blastradius.exe
Compression=lzma2
SolidCompression=yes

[InstallDelete]
; Libraries of an older version must not be picked up by this one.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\build\installer\app\blastradius\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Code]
const
  EnvironmentKey = 'Environment';

function UserPath(): string;
begin
  if not RegQueryStringValue(HKCU, EnvironmentKey, 'Path', Result) then
    Result := '';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Path, Folder: string;
begin
  if CurStep <> ssPostInstall then
    exit;
  Path := UserPath();
  Folder := ExpandConstant('{app}');
  if Pos(';' + Uppercase(Folder) + ';', ';' + Uppercase(Path) + ';') > 0 then
    exit;
  if (Path <> '') and (Path[Length(Path)] <> ';') then
    Path := Path + ';';
  RegWriteExpandStringValue(HKCU, EnvironmentKey, 'Path', Path + Folder);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Path: string;
  Start: Integer;
  Folder: string;
begin
  if CurUninstallStep <> usPostUninstall then
    exit;
  Folder := ExpandConstant('{app}');
  Path := ';' + UserPath() + ';';
  Start := Pos(';' + Uppercase(Folder) + ';', Uppercase(Path));
  if Start = 0 then
    exit;
  Delete(Path, Start, Length(Folder) + 1);
  RegWriteExpandStringValue(HKCU, EnvironmentKey, 'Path', Copy(Path, 2, Length(Path) - 2));
end;

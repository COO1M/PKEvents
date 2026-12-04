param([switch] $HelperOnly)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$project = $PSScriptRoot
$build = Join-Path $project '.build'
$python = Join-Path $project '.venv\Scripts\python.exe'
$dotnet = Join-Path $build 'dotnet\dotnet.exe'
$envNames = @('TEMP','TMP','APPDATA','LOCALAPPDATA','DOTNET_CLI_HOME','DOTNET_CLI_TELEMETRY_OPTOUT','DOTNET_NOLOGO',
    'DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE','NUGET_PACKAGES','NUGET_HTTP_CACHE_PATH',
    'NUGET_PLUGINS_CACHE_PATH','NUGET_SCRATCH','PIP_CACHE_DIR','PYINSTALLER_CONFIG_DIR',
    'PYTHONPYCACHEPREFIX','PYTHONUSERBASE')
$previous = @{}
foreach ($name in $envNames) { $previous[$name] = [Environment]::GetEnvironmentVariable($name) }

Push-Location -LiteralPath $project
try {
    $directories = @{
        TEMP='tmp'; TMP='tmp'; APPDATA='roaming'; LOCALAPPDATA='local'; DOTNET_CLI_HOME='cli-home'; NUGET_PACKAGES='nuget\packages';
        NUGET_HTTP_CACHE_PATH='nuget\http'; NUGET_PLUGINS_CACHE_PATH='nuget\plugins';
        NUGET_SCRATCH='nuget\scratch'; PIP_CACHE_DIR='pip'; PYINSTALLER_CONFIG_DIR='pyinstaller-cache';
        PYTHONPYCACHEPREFIX='pycache'; PYTHONUSERBASE='python-user'
    }
    foreach ($name in $directories.Keys) {
        $location = Join-Path $build $directories[$name]
        New-Item -ItemType Directory -Path $location -Force | Out-Null
        [Environment]::SetEnvironmentVariable($name, $location)
    }
    $env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
    $env:DOTNET_NOLOGO = '1'
    $env:DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE = 'true'
    if (!(Test-Path -LiteralPath $python)) { throw 'Expected project Python at .venv\Scripts\python.exe.' }
    if (!(Test-Path -LiteralPath $dotnet)) { & $python -B tools/bootstrap_sdk.py }
    $locations = & $dotnet nuget locals all --list
    foreach ($line in $locations) {
        $location = ($line -split ': ', 2)[1]
        if (!$location -or !([IO.Path]::GetFullPath($location).StartsWith($build + '\', [StringComparison]::OrdinalIgnoreCase))) {
            throw "Unexpected NuGet location: $line"
        }
    }
    $locations | Write-Output
    & $python -B tools/restore_feed.py
    $configuration = @'
<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <packageSources>
    <clear />
    <add key="local-feed" value="nuget/feed" />
  </packageSources>
</configuration>
'@
    $nugetConfig = Join-Path $build 'NuGet.Config'
    Set-Content -LiteralPath $nugetConfig -Value $configuration -Encoding utf8
    $artifacts = Join-Path $build 'dotnet-artifacts'
    $helper = Join-Path $build 'helper\PKEvents'
    & $dotnet restore helper/SaveEditor.csproj --locked-mode --runtime win-x64 --configfile $nugetConfig --artifacts-path $artifacts '-p:SelfContained=true'
    & $dotnet publish helper/SaveEditor.csproj -c Release -r win-x64 --self-contained true --no-restore --disable-build-servers --artifacts-path $artifacts -o $helper
    if ($HelperOnly) { return }

    $packager = Join-Path $build 'packaging-deps'
    if (!(Test-Path -LiteralPath (Join-Path $packager 'pyinstaller-6.22.0.dist-info'))) {
        & $python -B -m pip --isolated install --cache-dir $env:PIP_CACHE_DIR --disable-pip-version-check --upgrade --target $packager 'pyinstaller==6.22.0'
    }
    & $python -B tools/package_app.py
}
finally {
    Pop-Location
    foreach ($name in $envNames) { [Environment]::SetEnvironmentVariable($name, $previous[$name]) }
}

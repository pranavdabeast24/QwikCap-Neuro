# Sets up QwikCap's optional handwriting reader on Windows 11 (about 5 GB, once).
# Fixed versions from the publishers' own pages; every file is checked before it is used.
# The Vulkan build of llama.cpp uses the graphics card's normal driver, so CUDA is not needed.
$ErrorActionPreference = "Stop"
$target = Join-Path $env:LOCALAPPDATA "QwikCap\handwriting"
New-Item -ItemType Directory -Force -Path $target | Out-Null
Set-Location -LiteralPath $target

function Get-Checked($name, $sha256, $address) {
    if ((Test-Path -LiteralPath $name) -and ((Get-FileHash -LiteralPath $name -Algorithm SHA256).Hash -eq $sha256)) {
        Write-Host "Already here: $name"; return
    }
    Write-Host "Downloading $name"
    & "$env:SystemRoot\System32\curl.exe" -fL --retry 3 -C - -o "$name.part" $address
    if ($LASTEXITCODE -ne 0) { throw "Could not download $name. Check the internet connection and run this again." }
    if ((Get-FileHash -LiteralPath "$name.part" -Algorithm SHA256).Hash -ne $sha256) {
        Remove-Item -LiteralPath "$name.part"; throw "The download of $name was damaged. Run this again."
    }
    Move-Item -Force -LiteralPath "$name.part" -Destination $name
}

try {
    Get-Checked "llama-b13726-bin-win-vulkan-x64.zip" "a8850b42cdcea9f407c748c1dad116472f9f862d83491ec6a60a15cc4ca5cac5" "https://github.com/ggml-org/llama.cpp/releases/download/b13726/llama-b13726-bin-win-vulkan-x64.zip"
    Get-Checked "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf" "30ba2c7dd3127a4561b6cba9d13d0f711c91bdb38742e2f56d73c8cb596bd06d" "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/1cd86afb9a95c410a6038ab3b40d8b578c892266/mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf"
    Get-Checked "Qwen3VL-4B-Instruct-Q8_0.gguf" "054721f478bc5fa6beffb7f38eae575d45298f88cbb8d2f83ef675a727863eb1" "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/1cd86afb9a95c410a6038ab3b40d8b578c892266/Qwen3VL-4B-Instruct-Q8_0.gguf"
    if (Test-Path engine.new) { Remove-Item -Recurse -Force engine.new }
    Expand-Archive -LiteralPath "llama-b13726-bin-win-vulkan-x64.zip" -DestinationPath engine.new
    if (-not (Get-ChildItem engine.new -Recurse -Filter llama-server.exe)) { throw "llama-server.exe is missing from the download." }
    if (Test-Path engine) { Remove-Item -Recurse -Force engine }
    Rename-Item engine.new engine
    Write-Host "Done. Close QwikCap if it is open, then open it again."
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
}

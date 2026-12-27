#!/bin/bash
# Sets up QwikCap's optional handwriting reader on an Apple silicon Mac (about 5 GB, once).
# Fixed versions from the publishers' own pages; every file is checked before it is used.
set -euo pipefail
target="$HOME/Library/Application Support/QwikCap/handwriting"
mkdir -p "$target"
cd "$target"

get() {  # name, sha256, address
  if [ -f "$1" ] && [ "$(shasum -a 256 "$1" | cut -d' ' -f1)" = "$2" ]; then echo "Already here: $1"; return; fi
  echo "Downloading $1"
  curl -fL --retry 3 -C - -o "$1.part" "$3"
  if [ "$(shasum -a 256 "$1.part" | cut -d' ' -f1)" != "$2" ]; then
    rm -f "$1.part"; echo "The download of $1 was damaged. Run this again."; exit 1
  fi
  mv "$1.part" "$1"
}

get "llama-b13726-bin-macos-arm64.tar.gz" "51f936d10509efdfce0ceb6f438037e240de186cd1c598c8df38e20519866bef" "https://github.com/ggml-org/llama.cpp/releases/download/b13726/llama-b13726-bin-macos-arm64.tar.gz"
get "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf" "30ba2c7dd3127a4561b6cba9d13d0f711c91bdb38742e2f56d73c8cb596bd06d" "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/1cd86afb9a95c410a6038ab3b40d8b578c892266/mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf"
get "Qwen3VL-4B-Instruct-Q8_0.gguf" "054721f478bc5fa6beffb7f38eae575d45298f88cbb8d2f83ef675a727863eb1" "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/1cd86afb9a95c410a6038ab3b40d8b578c892266/Qwen3VL-4B-Instruct-Q8_0.gguf"
rm -rf engine.new && mkdir engine.new
tar -xzf "llama-b13726-bin-macos-arm64.tar.gz" -C engine.new
[ -n "$(find engine.new -name llama-server -type f)" ] || { echo "llama-server is missing from the download."; exit 1; }
rm -rf engine && mv engine.new engine
echo "Done. Close QwikCap if it is open, then open it again."

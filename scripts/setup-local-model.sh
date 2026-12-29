#!/bin/bash
# Set up Aura's local AI wallpaper models, run through stable-diffusion.cpp's sd-cli.
#
#   scripts/setup-local-model.sh [MODEL...]           download + verify (default: z-image-turbo)
#   scripts/setup-local-model.sh [MODEL...] --check   only report what is installed
#
# MODEL is one of:
#   z-image-turbo      the light model (Apache-2.0), ~7.9 GB, about 42 s per wallpaper
#   krea2-turbo        heavier: Krea 2 Turbo Q6_K + Qwen3-VL 4B + Wan 2.1 VAE, ~15 GB, about 84 s
#                      (Krea 2 Community License: free under US$1M yearly revenue; asks for
#                      content filtering and its Acceptable Use Policy)
#   ernie-image-turbo  heavier: ERNIE-Image-Turbo Q8_0 + Ministral 3 3B + FLUX.2 VAE, ~12.7 GB,
#                      about 58 s (Apache-2.0)
# Pick the model in Configure Aura Wallpaper… → General → Local model.
#
# Most people do not run this by hand: `aura-theme-generator local-ai install` fetches a
# ready-made sd-cli for the computer's graphics card (AMD, Intel or NVIDIA) and then runs this
# script for the models, with AURA_LOCAL_AI_DIR set to the folder from Aura's settings.
#
# Model files are not backed up (they can be downloaded again). sd-cli can also be built by hand
# from https://github.com/leejet/stable-diffusion.cpp, here with CUDA inside the agent-os sandbox:
#   git clone --depth 1 --recurse-submodules https://github.com/leejet/stable-diffusion.cpp
#   cmake -B build -DSD_CUDA=ON -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=120 \
#         -DCMAKE_CUDA_FLAGS=-allow-unsupported-compiler      # sm_120 = RTX 50-series
#   cmake --build build --target sd-cli -j8                   # needs ~16 GB RAM, ~30 min
#   install -m 755 build/bin/sd-cli "$DEST/bin/sd-cli"
set -euo pipefail
DEST="${AURA_LOCAL_AI_DIR:-$HOME/.local/share/aura/local-model}"
mkdir -p "$DEST/models" "$DEST/bin"

# Prints "repo  path-in-repo  saved-as  sha256" lines for a model.
files_for() {
  case "$1" in
    z-image-turbo) cat <<'EOF'
leejet/Z-Image-Turbo-GGUF z_image_turbo-Q6_K.gguf z_image_turbo-Q6_K.gguf 319f627beac8059b7546f36a7b4d5097b7f4ee6a1fc37585d0f75ca1d12d01af
unsloth/Qwen3-4B-Instruct-2507-GGUF Qwen3-4B-Instruct-2507-Q4_K_M.gguf Qwen3-4B-Instruct-2507-Q4_K_M.gguf 3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597
Tongyi-MAI/Z-Image-Turbo vae/diffusion_pytorch_model.safetensors z_image_turbo_vae.safetensors f5b59a26851551b67ae1fe58d32e76486e1e812def4696a4bea97f16604d40a3
EOF
      ;;
    krea2-turbo) cat <<'EOF'
realrebelai/KREA-2_GGUFs TURBO/Krea-2-Turbo-Q6_K.gguf Krea-2-Turbo-Q6_K.gguf d95c232c7835d5fc2b35b8f0ddef0606cc59e0162754ef7e4047327f64ca67a9
Qwen/Qwen3-VL-4B-Instruct-GGUF Qwen3VL-4B-Instruct-Q8_0.gguf Qwen3VL-4B-Instruct-Q8_0.gguf 054721f478bc5fa6beffb7f38eae575d45298f88cbb8d2f83ef675a727863eb1
Comfy-Org/Wan-2.1 split_files/vae/wan_2.1_vae.safetensors wan_2.1_vae.safetensors 2fc39d31359a4b0a64f55876d8ff7fa8d780956ae2cb13463b0223e15148976b
EOF
      ;;
    ernie-image-turbo) cat <<'EOF'
unsloth/ERNIE-Image-Turbo-GGUF ernie-image-turbo-Q8_0.gguf ernie-image-turbo-Q8_0.gguf c90af9c9a2cf6f7d0404c3fb17e84391c59b240362284f702168f8d71cfeba5d
unsloth/Ministral-3-3B-Instruct-2512-GGUF Ministral-3-3B-Instruct-2512-Q8_0.gguf Ministral-3-3B-Instruct-2512-Q8_0.gguf 920163471715241a9d99367d507e2ad94d1ebc34d0d169d25e5d97a49ec72556
Comfy-Org/ERNIE-Image vae/flux2-vae.safetensors flux2-vae.safetensors d64f3a68e1cc4f9f4e29b6e0da38a0204fe9a49f2d4053f0ec1fa1ca02f9c4b5
EOF
      ;;
    *) echo "unknown model: $1 (z-image-turbo, krea2-turbo or ernie-image-turbo)" >&2; return 1 ;;
  esac
}

check_only=0
models=()
for arg in "$@"; do
  if [[ "$arg" == "--check" ]]; then check_only=1; else models+=("$arg"); fi
done
(( ${#models[@]} )) || models=(z-image-turbo)

status=0
for model in "${models[@]}"; do
  entries=$(files_for "$model") || { status=1; continue; }
  echo "== $model"
  while read -r repo path name sum; do
    out="$DEST/models/$name"
    if [[ -f "$out" ]] && echo "$sum  $out" | sha256sum -c --quiet 2>/dev/null; then
      echo "ok       $name"
      continue
    fi
    if (( check_only )); then echo "missing  $name"; status=1; continue; fi
    echo "fetching $name"
    curl -L --fail --retry 5 --retry-delay 5 -C - -s -S -o "$out.part" "https://huggingface.co/$repo/resolve/main/$path"
    if echo "$sum  $out.part" | sha256sum -c --quiet; then
      mv "$out.part" "$out"
      echo "ok       $name"
    else
      echo "CHECKSUM MISMATCH for $name (left as $out.part)" >&2
      status=1
    fi
  done <<<"$entries"
done

if [[ -x "$DEST/bin/sd-cli" ]]; then echo "ok       bin/sd-cli"; else echo "missing  bin/sd-cli (aura-theme-generator local-ai install fetches it, or build it: see the top of this script)"; status=1; fi
exit $status

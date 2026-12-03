#!/bin/bash
# Set up Aura's local AI wallpaper fallback (Z-Image Turbo via stable-diffusion.cpp).
#
#   scripts/setup-local-model.sh            download + verify the model files (~7.9 GB)
#   scripts/setup-local-model.sh --check    only report what is installed
#
# Model files are not backed up (they can be downloaded again). The sd-cli binary is built from
# https://github.com/leejet/stable-diffusion.cpp with CUDA, inside the agent-os sandbox:
#   git clone --depth 1 --recurse-submodules https://github.com/leejet/stable-diffusion.cpp
#   cmake -B build -DSD_CUDA=ON -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=120 \
#         -DCMAKE_CUDA_FLAGS=-allow-unsupported-compiler      # sm_120 = RTX 50-series
#   cmake --build build --target sd-cli -j8                   # needs ~16 GB RAM, ~30 min
#   install -m 755 build/bin/sd-cli "$DEST/bin/sd-cli"
set -euo pipefail
DEST="${AURA_LOCAL_AI_DIR:-$HOME/.local/share/aura/local-model}"
mkdir -p "$DEST/models" "$DEST/bin"

# repo  path-in-repo  saved-as  sha256
FILES=(
  "leejet/Z-Image-Turbo-GGUF z_image_turbo-Q6_K.gguf z_image_turbo-Q6_K.gguf 319f627beac8059b7546f36a7b4d5097b7f4ee6a1fc37585d0f75ca1d12d01af"
  "unsloth/Qwen3-4B-Instruct-2507-GGUF Qwen3-4B-Instruct-2507-Q4_K_M.gguf Qwen3-4B-Instruct-2507-Q4_K_M.gguf 3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597"
  "Tongyi-MAI/Z-Image-Turbo vae/diffusion_pytorch_model.safetensors z_image_turbo_vae.safetensors f5b59a26851551b67ae1fe58d32e76486e1e812def4696a4bea97f16604d40a3"
)

check_only=0
[[ "${1:-}" == "--check" ]] && check_only=1

status=0
for entry in "${FILES[@]}"; do
  read -r repo path name sum <<<"$entry"
  out="$DEST/models/$name"
  if [[ -f "$out" ]] && echo "$sum  $out" | sha256sum -c --quiet 2>/dev/null; then
    echo "ok       $name"
    continue
  fi
  if (( check_only )); then echo "missing  $name"; status=1; continue; fi
  echo "fetching $name"
  curl -L --fail --retry 3 -C - -s -S -o "$out.part" "https://huggingface.co/$repo/resolve/main/$path"
  if echo "$sum  $out.part" | sha256sum -c --quiet; then
    mv "$out.part" "$out"
    echo "ok       $name"
  else
    echo "CHECKSUM MISMATCH for $name" >&2
    status=1
  fi
done

if [[ -x "$DEST/bin/sd-cli" ]]; then echo "ok       bin/sd-cli"; else echo "missing  bin/sd-cli (build it, see the top of this script)"; status=1; fi
exit $status

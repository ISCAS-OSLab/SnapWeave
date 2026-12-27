# Source from the artifact checkout, after copying to config/build.local.sh.
# Build-machine options only; NOT the installer's .env or the SDK env file.
export ONECLICK_ARTIFACT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
export CUBE_SOURCE_DIR="$ONECLICK_ARTIFACT_ROOT/_work/CubeSandbox"
export ONE_CLICK_BUILD_ENV_FILE="$ONECLICK_ARTIFACT_ROOT/config/build.local.sh"
export BUILDER_IMAGE='snapweave-cube-builder'
export CUBE_VERSION='v0.7.0'
export CUBE_COMMIT='a706c83e53b2dbe03b78985421d1612fbdb183e9'
export ONE_CLICK_DIST_VERSION='snapweave'
# Limits concurrent build tracks, not every compiler's internal thread count.
export ONE_CLICK_BUILD_JOBS=2
export ONE_CLICK_CUBE_KERNEL_VMLINUX="$ONECLICK_ARTIFACT_ROOT/cache/vmlinux"
# Optional, only if embedding a default envd into cubemaster-cli:
# export ENVD_LOCAL_PATH='/absolute/path/to/envd'
# Optional prebuilt dashboard; otherwise the HOST needs Node.js/npm:
# export ONE_CLICK_WEB_DIST_DIR='/absolute/path/to/web/dist'
# Local Guest rootfs workaround (pinned base; AppStream disabled after 404):
# export ONE_CLICK_GUEST_IMAGE_DOCKERFILE="$ONECLICK_ARTIFACT_ROOT/config/guest-image.Dockerfile"
# export ONE_CLICK_GUEST_IMAGE_CONTEXT_DIR="$CUBE_SOURCE_DIR/deploy/guest-image"
# If a localhost HTTP(S) proxy is required, forward the environment separately
# for image construction and component compilation. Do not put credentials here.
# export BUILDER_BUILD_ARGS='--network=host --build-arg HTTP_PROXY --build-arg HTTPS_PROXY --build-arg NO_PROXY'
# export BUILDER_RUN_EXTRA_MOUNTS='--network=host -e HTTP_PROXY -e HTTPS_PROXY -e NO_PROXY'
# For PVM hosts only; the normal KVM experiments do not need this:
# export ONE_CLICK_CUBE_KERNEL_PVM_VMLINUX='/absolute/path/to/vmlinux-pvm'

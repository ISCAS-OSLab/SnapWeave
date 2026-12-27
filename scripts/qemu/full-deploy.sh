#!/usr/bin/env bash
# Only run in the VM created by full_run.sh.
set -euo pipefail
[[ $(hostname) == snapweave-full && -b /dev/disk/by-id/virtio-sw-cube-data ]]
mountpoint -q /data/cubelet
ip=$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<NF;i++) if ($i=="src") print $(i+1)}')
[[ -n $ip ]]
bundle=_work/CubeSandbox/deploy/one-click/dist/cube-sandbox-one-click-snapweave
umask 077
if [[ ! -f "$bundle/.env" ]]; then
    cp "$bundle/env.example" "$bundle/.env"
    echo 'CUBEMASTER_NATIVE_ROOTFS_EXPORT_ENABLED=0' >> "$bundle/.env"
    if docker image inspect cube-sandbox-cn.tencentcloudcr.com/cube-sandbox/cube-proxy:v0.7.0 >/dev/null 2>&1; then
        echo 'MIRROR=cn' >> "$bundle/.env"
    fi
    printf '\nCUBE_SANDBOX_NODE_IP=%s\nCUBE_API_KEY=%s\n' "$ip" "$(openssl rand -hex 24)" >> "$bundle/.env"
fi
grep -q '^CUBE_API_KEY=.' "$bundle/.env"
{
    echo 'export CUBE_API_URL=http://127.0.0.1:3000'
    printf 'export CUBE_PROXY_NODE_IP=%s\n' "$ip"
    sed -n 's/^CUBE_API_KEY=/export CUBE_API_KEY=/p' "$bundle/.env"
} >config/env.local.sh
sudo mkdir -p /data/cubelet/log
bash scripts/cube_run.sh install --execute

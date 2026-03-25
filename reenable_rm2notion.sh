#!/bin/sh
# Run this after any reMarkable firmware update to restore rm2notion
# Usage: sh /home/root/reenable_rm2notion.sh

echo "==> Restoring /opt symlink..."
rm -rf /opt 2>/dev/null
ln -s /home/opt_new /opt
echo "    Done: /opt -> /home/opt_new"

echo "==> Reinstalling systemd service..."
cat > /etc/systemd/system/rm2notion.service << 'SVCEOF'
[Unit]
Description=rm2notion — Sync reMarkable notes to Notion
After=network-online.target xochitl.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/opt/bin/python3 /opt/rm2notion/rm2notion.py daemon
Restart=on-failure
RestartSec=60
StandardOutput=journal
StandardError=journal
Environment=HOME=/home/root
Environment=PATH=/opt/bin:/opt/sbin:/usr/bin:/usr/sbin:/bin:/sbin

[Install]
WantedBy=multi-user.target
SVCEOF

systemctl daemon-reload
systemctl enable rm2notion
systemctl start rm2notion
echo "    Done: service enabled and started"

echo "==> Re-registering page templates..."
cp /home/opt_new/rm2notion/templates/command_capture_portrait.png \
   /usr/share/remarkable/templates/command_capture.png 2>/dev/null
cp /home/opt_new/rm2notion/templates/command_capture_landscape.png \
   /usr/share/remarkable/templates/command_capture_ls.png 2>/dev/null

/opt/bin/python3 << 'PYEOF'
import json
path = "/usr/share/remarkable/templates/templates.json"
with open(path) as f:
    data = json.load(f)
templates = data["templates"] if isinstance(data, dict) else data
names = [t.get("filename", "") for t in templates]
if "command_capture" not in names:
    templates.append({"name": "Command Capture", "filename": "command_capture",
                       "iconCode": "\ue9d3", "landscape": False, "categories": ["Custom"]})
if "command_capture_ls" not in names:
    templates.append({"name": "Command Capture LS", "filename": "command_capture_ls",
                       "iconCode": "\ue9d3", "landscape": True, "categories": ["Custom"]})
if isinstance(data, dict):
    data["templates"] = templates
with open(path, "w") as f:
    json.dump(data, f, indent=2)
print("    Done: templates registered")
PYEOF

echo ""
echo "==> rm2notion fully restored!"
echo "    If templates don't appear on tablet, run: systemctl restart xochitl"

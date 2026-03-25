#!/bin/bash
# ===========================================================================
# rm2notion setup script — Run this ON your reMarkable 2 via SSH
#
# This script:
#   1. Installs Python 3 via Toltec (if not already installed)
#   2. Copies rm2notion.py to /opt/rm2notion/
#   3. Creates the config file for you to fill in
#   4. Sets up a systemd service for automatic sync
#
# Usage:
#   1. SCP this entire rm2notion folder to your reMarkable:
#        scp -r rm2notion/ root@remarkable:/tmp/
#   2. SSH into your reMarkable:
#        ssh root@remarkable
#   3. Run the setup:
#        bash /tmp/rm2notion/setup.sh
# ===========================================================================

set -e

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${GREEN}"
echo "╔══════════════════════════════════════════════╗"
echo "║          rm2notion — Setup Script            ║"
echo "║    Sync reMarkable notes → Notion            ║"
echo "╚══════════════════════════════════════════════╝"
echo -e "${NC}"

# ---------------------------------------------------------------------------
# Step 1: Check if we're on a reMarkable
# ---------------------------------------------------------------------------
if [ ! -f /usr/share/remarkable/update.conf ]; then
    echo -e "${YELLOW}Warning: This doesn't look like a reMarkable tablet.${NC}"
    echo "Continuing anyway (useful for testing)..."
fi

# ---------------------------------------------------------------------------
# Step 2: Install Toltec + Python if needed
# ---------------------------------------------------------------------------
echo ""
echo -e "${GREEN}[1/5] Checking for Python 3...${NC}"

if command -v python3 &>/dev/null; then
    PYTHON=$(command -v python3)
    echo "  Found Python 3 at: $PYTHON"
else
    echo "  Python 3 not found. Installing via Toltec..."

    # Check if Toltec is installed
    if ! command -v opkg &>/dev/null; then
        echo ""
        echo -e "${YELLOW}Toltec package manager is not installed.${NC}"
        echo "Toltec is the community package manager for reMarkable tablets."
        echo ""
        echo "To install Toltec, run:"
        echo "  wget http://toltec-dev.org/bootstrap -O - | bash"
        echo ""
        echo "Then re-run this setup script."
        echo ""
        echo "Alternatively, you can install Python manually:"
        echo "  opkg install python3 python3-light"
        echo ""
        exit 1
    fi

    opkg update
    opkg install python3 python3-light
    PYTHON=$(command -v python3)
    echo "  Installed Python 3 at: $PYTHON"
fi

# Verify Python works
$PYTHON --version || {
    echo -e "${RED}Python 3 installation failed!${NC}"
    exit 1
}

# ---------------------------------------------------------------------------
# Step 3: Install rm2notion
# ---------------------------------------------------------------------------
echo ""
echo -e "${GREEN}[2/5] Installing rm2notion...${NC}"

INSTALL_DIR="/opt/rm2notion"
mkdir -p "$INSTALL_DIR"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cp "$SCRIPT_DIR/rm2notion.py" "$INSTALL_DIR/rm2notion.py"
chmod +x "$INSTALL_DIR/rm2notion.py"

# Create symlink for easy CLI access
ln -sf "$INSTALL_DIR/rm2notion.py" /usr/local/bin/rm2notion 2>/dev/null || true

echo "  Installed to: $INSTALL_DIR/rm2notion.py"

# ---------------------------------------------------------------------------
# Step 3b: Install reMarkable page templates
# ---------------------------------------------------------------------------
echo ""
echo -e "${GREEN}[2b/5] Installing reMarkable page templates...${NC}"

TEMPLATE_DIR="/usr/share/remarkable/templates"
if [ -d "$TEMPLATE_DIR" ]; then
    # Copy template PNGs
    if [ -d "$SCRIPT_DIR/templates" ]; then
        cp "$SCRIPT_DIR/templates/command_capture_portrait.png" "$TEMPLATE_DIR/command_capture.png" 2>/dev/null
        cp "$SCRIPT_DIR/templates/command_capture_landscape.png" "$TEMPLATE_DIR/command_capture_ls.png" 2>/dev/null

        # Add template entries to templates.json if not already present
        TEMPLATES_JSON="$TEMPLATE_DIR/templates.json"
        if [ -f "$TEMPLATES_JSON" ]; then
            # Check if already installed
            if ! grep -q "command_capture" "$TEMPLATES_JSON"; then
                # Insert before the last ] in the JSON array
                python3 -c "
import json
with open('$TEMPLATES_JSON') as f:
    data = json.load(f)
templates = data.get('templates', data) if isinstance(data, dict) else data
new_templates = [
    {
        'name': 'Command Capture',
        'filename': 'command_capture',
        'iconCode': '\\\\ue9d3',
        'landscape': False,
        'categories': ['Custom']
    },
    {
        'name': 'Command Capture LS',
        'filename': 'command_capture_ls',
        'iconCode': '\\\\ue9d3',
        'landscape': True,
        'categories': ['Custom']
    }
]
if isinstance(data, dict):
    data['templates'].extend(new_templates)
else:
    data.extend(new_templates)
with open('$TEMPLATES_JSON', 'w') as f:
    json.dump(data, f, indent=2)
" 2>/dev/null && echo "  Templates registered in templates.json" || echo "  Could not auto-register templates (you can add manually)"
            else
                echo "  Templates already registered"
            fi
        fi
        echo "  Installed templates to: $TEMPLATE_DIR"
        echo -e "  ${YELLOW}Note: Restart xochitl for templates to appear:${NC}"
        echo "    systemctl restart xochitl"
    else
        echo "  No template files found in $SCRIPT_DIR/templates/"
    fi
else
    echo "  Template directory not found (expected $TEMPLATE_DIR)"
    echo "  You can manually copy the PNGs later."
fi

# ---------------------------------------------------------------------------
# Step 4: Create config
# ---------------------------------------------------------------------------
echo ""
echo -e "${GREEN}[3/5] Setting up configuration...${NC}"

CONFIG_DIR="$HOME/.config/rm2notion"
CONFIG_FILE="$CONFIG_DIR/config.json"
mkdir -p "$CONFIG_DIR"

if [ -f "$CONFIG_FILE" ]; then
    echo "  Config already exists at: $CONFIG_FILE"
    echo "  Keeping existing config."
else
    cat > "$CONFIG_FILE" << 'CONFIGEOF'
{
  "notion_api_key": "YOUR_NOTION_INTEGRATION_TOKEN",
  "notion_database_id": "YOUR_NOTION_DATABASE_ID",
  "default_status": "Backlog",
  "default_priority": "Normal",
  "default_queue_label": "Founder To-Do",
  "default_task_type": "General",
  "ocr_provider": "none",
  "myscript_app_key": "",
  "myscript_hmac_key": "",
  "google_vision_api_key": "",
  "sync_interval_minutes": 15,
  "sync_notebooks": ["Sync to notion"],
  "sync_folders": [],
  "ignored_notebooks": [],
  "folder_task_type_map": {
    "dev": "Dev",
    "code": "Dev",
    "security": "Secure Coding",
    "marketing": "Marketing",
    "content": "Content",
    "finance": "Finance",
    "admin": "Admin",
    "ops": "Ops",
    "creative": "Creative"
  },
  "log_level": "INFO"
}
CONFIGEOF
    echo "  Created config at: $CONFIG_FILE"
fi

# ---------------------------------------------------------------------------
# Step 5: Set up systemd service
# ---------------------------------------------------------------------------
echo ""
echo -e "${GREEN}[4/5] Setting up systemd service...${NC}"

cat > /etc/systemd/system/rm2notion.service << SERVICEEOF
[Unit]
Description=rm2notion — Sync reMarkable notes to Notion
After=network-online.target xochitl.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=$PYTHON $INSTALL_DIR/rm2notion.py daemon
Restart=on-failure
RestartSec=60
StandardOutput=journal
StandardError=journal
Environment=HOME=/home/root

[Install]
WantedBy=multi-user.target
SERVICEEOF

systemctl daemon-reload
echo "  Created systemd service: rm2notion.service"

# Also create a cron alternative for simpler setups
CRON_SCRIPT="$INSTALL_DIR/sync-cron.sh"
cat > "$CRON_SCRIPT" << CRONEOF
#!/bin/bash
# rm2notion cron job — runs a single sync
# Add to crontab: */15 * * * * /opt/rm2notion/sync-cron.sh
export HOME=/home/root
$PYTHON $INSTALL_DIR/rm2notion.py sync >> $CONFIG_DIR/rm2notion.log 2>&1
CRONEOF
chmod +x "$CRON_SCRIPT"

# ---------------------------------------------------------------------------
# Step 6: Print next steps
# ---------------------------------------------------------------------------
echo ""
echo -e "${GREEN}[5/5] Setup complete!${NC}"
echo ""
echo "╔══════════════════════════════════════════════════════════════╗"
echo "║                     NEXT STEPS                             ║"
echo "╠══════════════════════════════════════════════════════════════╣"
echo "║                                                            ║"
echo "║  1. Create a Notion integration:                           ║"
echo "║     → https://www.notion.so/my-integrations               ║"
echo "║     → Click 'New integration'                              ║"
echo "║     → Name it 'rm2notion'                                  ║"
echo "║     → Copy the 'Internal Integration Token'                ║"
echo "║                                                            ║"
echo "║  2. Share your Notes database with the integration:        ║"
echo "║     → Open your Notes database in Notion                   ║"
echo "║     → Click ••• → Connections → Add rm2notion              ║"
echo "║                                                            ║"
echo "║  3. Edit the config file:                                  ║"
echo "║     vi ~/.config/rm2notion/config.json                     ║"
echo "║     → Paste your Notion token as 'notion_api_key'          ║"
echo "║                                                            ║"
echo "║  4. (Optional) Set up OCR for handwriting:                 ║"
echo "║     → Sign up at https://developer.myscript.com/           ║"
echo "║     → Add your app key and HMAC key to the config          ║"
echo "║     → Set 'ocr_provider' to 'myscript'                    ║"
echo "║                                                            ║"
echo "║  5. Test it:                                               ║"
echo "║     rm2notion list                  # see your notebooks   ║"
echo "║     rm2notion sync                  # run a sync           ║"
echo "║     rm2notion status                # check sync state     ║"
echo "║                                                            ║"
echo "║  6. Enable auto-sync (choose one):                        ║"
echo "║                                                            ║"
echo "║     Option A — systemd (recommended):                     ║"
echo "║       systemctl enable rm2notion                           ║"
echo "║       systemctl start rm2notion                            ║"
echo "║                                                            ║"
echo "║     Option B — cron:                                       ║"
echo "║       crontab -e                                           ║"
echo "║       */15 * * * * /opt/rm2notion/sync-cron.sh             ║"
echo "║                                                            ║"
echo "╚══════════════════════════════════════════════════════════════╝"
echo ""
echo -e "Config:  ${YELLOW}$CONFIG_FILE${NC}"
echo -e "Log:     ${YELLOW}$CONFIG_DIR/rm2notion.log${NC}"
echo -e "Script:  ${YELLOW}$INSTALL_DIR/rm2notion.py${NC}"
echo ""

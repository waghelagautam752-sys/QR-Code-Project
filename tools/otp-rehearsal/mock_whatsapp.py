"""Local GTK fixture. No real contacts, network, or messaging integration."""

import json
import re
from pathlib import Path
import subprocess
import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

PHONE = "+12025550123"  # Reserved fictional NANP number.
JOB_ID = "00000000000000000000000000000006"


def main(result, rust_fixture):
    GLib.set_prgname("envision-otp-fixture")
    window = Gtk.Window(title="WhatsApp OTP rehearsal — LOCAL SIMULATION")
    window.set_default_size(520, 300)
    window.move(100, 100)
    window.connect("destroy", Gtk.main_quit)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_border_width(16)
    window.add(box)

    def entry(label):
        widget = Gtk.Entry()
        widget.set_placeholder_text(label)
        widget.get_accessible().set_name(label)
        return widget

    new_chat = Gtk.Button(label="New chat")
    phone = entry("Contact number")
    save = Gtk.Button(label="Save test contact")
    otp = entry("Synthetic OTP")
    deliver = Gtk.Button(label="Simulate delivery")
    label = Gtk.Label(label="No contact selected")
    state = {"chat_open": False, "contact_saved": False, "simulated_deliveries": 0}

    def update(message):
        label.set_text(message)
        result.write_text(json.dumps(state), encoding="utf-8")

    def open_chat(_):
        state["chat_open"] = True
        update("Enter the reserved test number")

    def save_contact(_):
        if state["chat_open"] and phone.get_text() == PHONE:
            state["contact_saved"] = True
            update("Test contact selected")

    def simulate(_):
        candidate = otp.get_text()
        if (not state["contact_saved"] or phone.get_text() != PHONE
                or state["simulated_deliveries"] or not re.fullmatch(r"[0-9]{6}", candidate)):
            return
        checked = subprocess.run([rust_fixture, "verify", JOB_ID, candidate], check=True,
                                 capture_output=True, text=True, timeout=5)
        if checked.stdout.strip() == "true":
            state["simulated_deliveries"] += 1
            update("Simulation passed — no message sent")

    new_chat.connect("clicked", open_chat)
    save.connect("clicked", save_contact)
    deliver.connect("clicked", simulate)
    for widget in (new_chat, phone, save, otp, deliver, label):
        box.pack_start(widget, False, False, 0)
    window.show_all()
    update("No contact selected")
    Gtk.main()


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])

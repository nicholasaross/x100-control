# Building a release, and installing it on the Pi

Ask Nick before you install a build.

- **Build:** `python3 tools/make_release.py` writes `x100-control.zip` in the folder above the repo.
  On Nick's Mac the repo is `~/Projects/x100-control`, so the zip is `~/Projects/x100-control.zip`.
  - The zip is stamped with a build ID, a hash of the released files. `x100ctl --version` and the
    service logs show it.
  - Build from a clean, committed tree.
  - Once Nick installs a build, tag its commit `build-<id>`.
  - It takes what's in the folder on disk, whether git has it or not, so anything private there has to be in its
    `SKIP_DIRS` or the like, as `greetings/` is.
- **Install,** from the repo folder on Nick's Mac:

      scp ../x100-control.zip x100-controller@x100-pi.local:
      ssh x100-controller@x100-pi.local
      rm -rf x100-control && unzip -q x100-control.zip && cd x100-control && sudo deploy/install.sh

  - Builds up to 3dc308bf left a root-owned cache file in the unpacked folder: their package check
    ran Python as root from it, which also imported the unpacked copy, not the installed one.
    install.sh now runs its Python with `-P` and clears any root-owned cache it finds there. The
    first install after them (6242a37a, 22 November) needed `sudo rm` once, and left nothing of
    root's behind, so a plain `rm` works now.

  - `install.sh` keeps bridge.env, listener.env, config/, models and clips. It clears anything else out of
    `/opt/x100-control`. Since 29 December it also keeps the copies of bridge.env that the plug's scripts make
    beside it (`bridge.env.bak-<date>-<time>`), which only root can then read. Before, it deleted them.
  - It ends by printing the installed build ID. Check that it matches the one make_release printed.
  - Older zips from before the move may still be in Nick's home folder. Never send those.
- **Install over SSH:** Nick's SSH key is on the Pi, so `scp` and read-only `ssh` commands work from
  his Mac. sudo there needs his password (`sudo -n true` fails). So run the install in a tab of his
  Terminal panel, as `ssh -t x100-controller@x100-pi.local 'rm -rf x100-control && unzip -q
  x100-control.zip && cd x100-control && sudo deploy/install.sh'`, and he types the password there.
  It ends with `Installed: … (build <id>, …)` and `Connection to x100-pi.local closed.`
  - The prompt doesn't time out: on 2 January 2027 it waited half an hour. To try something as root straight after the
    install, copy a script over with the zip and add it to the same command, so that one password does for both.
  - Leave it a minute before trying a command: until the plug's first reading, the bridge may not know if the projector
    is on ([bridge.md](bridge.md)).
- **The greetings go separately,** the first time and whenever a clip or a time changes. `scp -r greetings
  x100-controller@x100-pi.local:`, then in a tab of Nick's Terminal panel, for his password, the `sudo rsync` command
  in README.md (Greetings). It lets the `x100` user read them (on the Mac, only Nick can), and restarts just the
  listener. Its log should then say `greetings: 7 in /opt/x100-control/models/greetings`.
  - If a build goes in at the same time, put that `sudo rsync` first in the install's command. That's one password, and
    one restart. It worked on 29 December.
- **A new line for `listener.env` or `bridge.env` can go in the same way:** `sudo -v`, then `sudo tee -a` if the file
  doesn't have it yet, then `sudo deploy/install.sh`. When a setting is there twice, the first one counts. So to change
  one, first take the old line out, with `sudo sed -i "/^EXTRA_PHRASES=/d"`. That's how the phrases for HDMI 3 and 4
  went in on 29 December, from a file copied over with the zip.

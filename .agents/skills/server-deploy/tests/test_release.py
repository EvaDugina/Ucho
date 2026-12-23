"""Автономные проверки через Docker с Bash и Git. Все ветки и контейнеры тестовые."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "scripts" / "remote.sh"

# Состояние Docker вынесено из репозитория, чтобы проверить и защиту грязной копии.
DOCKER = r"""#!/bin/bash
set -eu
cd "$LAB"
echo "$*" >>calls
echo fake-private-message >&2
read -r id image status < live
case "$*" in
    "container inspect "*)
        case "$4" in
            *working_dir*) echo "$LAB/app";;
            *config_files*) echo "$LAB/app/docker-compose.yml,$LAB/compose.server.yml";;
            *config-hash*) echo "$config";;
            *compose.project*) echo "ucho bot ucho-bot";;
            *NetworkMode*) echo 'ucho_default 0';;
            *Mounts*)
                echo "bind $LAB/app/.logs /app/.logs true"
                echo "bind $LAB/vault /vault true"
                echo "bind $LAB/backups /backups true";;
            '{{.Id}} {{.Image}} {{.State.Status}}') echo "$id $image $status";;
            '{{.Image}} {{.State.Status}}') echo "$image $status";;
            '{{.Id}} {{.State.Status}} {{.State.StartedAt}}') echo "$id $status start";;
            '{{.State.StartedAt}}') echo start;;
            '{{.Created}}') if [[ $fault == changed ]]; then echo yesterday; else echo tomorrow; fi;;
            '{{.Id}}') echo "$id";;
            '{{.Image}}') echo "$image";;
            '{{.State.Status}}') echo "$status";;
            *) exit 44;;
        esac;;
    'container ls '*) echo "$id";;
    'image inspect '*)
        if [[ $5 == sha256:* ]]; then echo "$5"; else cat "$5"; fi;;
    'image tag '*)
        if [[ $3 == sha256:* ]]; then echo "$3" > "$4"; else cat "$3" > "$4"; fi;;
    'compose -p ucho -f docker-compose.yml -f ../compose.server.yml '*)
        [[ $VAULT_HOST_PATH == "$LAB/vault" && $BACKUP_HOST_PATH == "$LAB/backups" ]]
        shift 7
        case "$*" in
            'config --services') echo bot;;
            'config --images') echo ucho-bot;;
            'ps -q bot') echo "$id";;
            '-f - build bot')
                grep -q 'image: ucho-bot:candidate' || exit 47
                [[ $(cat "ucho-bot:rollback-${old#sha256:}") == "$old" ]]
                [[ $fault != build ]]
                echo "$new" > ucho-bot:candidate;;
            'up -d --no-deps --no-build --pull never --force-recreate bot')
                image=$(cat ucho-bot)
                echo "$next $image running" >live
                [[ $fault != switch || $image != "$new" ]];;
            *) exit 45;;
        esac;;
    'run --rm --pull never --network none '*)
        [[ $* == *"$new pytest "*"tests/smoke" && $fault != tests ]]
        if [[ $fault == race ]]; then git -C origin update-ref refs/heads/master "$before"; fi;;
    'exec '*)
        [[ $* == *'python -m deploy.verify_menu' ]]
        [[ $fault != both && ( $fault != menu || $image != "$new" ) ]];;
    'logs '*)
        echo 'aiogram.dispatcher - Run polling for bot'
        if [[ $fault == conflict && $image == "$new" ]]; then echo TelegramConflictError; fi;;
    *) exit 46;;
esac
"""


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.lab = Path(folder.name)
        self.app = self.lab / "app"
        self.old = "sha256:" + "a" * 64
        self.new = "sha256:" + "b" * 64
        self.env = dict(
            PATH=f"{self.lab}:/usr/bin:/bin", HOME=folder.name, LAB=folder.name,
            GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1",
            old=self.old, new=self.new, config="c" * 64, next="d" * 64, fault="",
        )
        self.git("init", "--bare", "origin")
        self.git("init", "-b", "master", "source")
        self.git("-C", "source", "remote", "add", "origin", str(self.lab / "origin"))
        self.before = self.commit("before")
        self.env["before"] = self.before
        self.git("-C", "source", "push", "origin", "master", "master:stable")
        self.git("clone", "-b", "stable", "origin", "app")
        self.target = self.commit("target")
        self.git("-C", "source", "push", "origin", "master")
        (self.app / ".git/info/exclude").write_text(".env\n")
        for file in ("app/.env", "compose.server.yml"):
            (self.lab / file).touch()
        for folder in ("app/.logs", "vault", "backups"):
            (self.lab / folder).mkdir()
        (self.lab / "live").write_text(f"{'e'*64} {self.old} running\n")
        (self.lab / "ucho-bot").write_text(self.old + "\n")
        self.stub("git", """#!/bin/bash
if [[ $* == 'remote get-url --all origin' ]]; then echo https://github.com/EvaDugina/Ucho.git
else exec /usr/bin/git "$@"; fi
""")
        self.stub("docker", DOCKER)
        self.stub("sleep", "#!/bin/bash\nexit 0\n")

    def stub(self, name, text):
        path = self.lab / name
        path.write_text(text)
        path.chmod(0o700)

    def git(self, *args):
        cmd = ["/usr/bin/git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
        return subprocess.run(cmd + list(args), env=self.env, cwd=self.lab, check=True,
                              text=True, capture_output=True).stdout.strip()

    def commit(self, label):
        (self.lab / "source/docker-compose.yml").touch()
        (self.lab / "source/version").write_text(label)
        self.git("-C", "source", "add", ".")
        self.git("-C", "source", "commit", "-m", label)
        return self.git("-C", "source", "rev-parse", "HEAD")

    def remote(self, *args, ok=True):
        result = subprocess.run(["bash", "-s", "--", *args], input=PACKAGE.read_text(),
                                cwd=self.lab, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertNotIn("fake-private-message", result.stdout + result.stderr)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout.strip()

    def publish(self):
        response = self.remote("check", self.target, self.before).split()
        self.assertEqual(response[:2], ["READY", self.before])
        self.git("-C", "source", "merge-base", "--is-ancestor", self.before, self.target)
        self.git("-C", "source", "push", "--no-follow-tags", "--recurse-submodules=no",
                 "origin", self.target + ":refs/heads/stable")
        return ["deploy", self.target, *response[1:]]

    def test_release_and_current(self):
        self.assertIn("LIVE " + self.target, self.remote(*self.publish()))
        args = self.remote("check", self.target, self.target).split()
        self.assertIn("CURRENT ", self.remote("deploy", self.target, *args[1:]))
        self.assertEqual((self.lab / "calls").read_text().count("up -d"), 1)

    def test_equal_branches_with_old_server(self):
        self.git("-C", "source", "push", "origin", "master:stable")
        args = self.remote("check", self.target, self.target).split()
        self.assertEqual(self.git("-C", "app", "rev-parse", "HEAD"), self.before)
        self.assertIn("LIVE " + self.target, self.remote("deploy", self.target, *args[1:]))
        self.assertEqual(self.git("-C", "app", "rev-parse", "HEAD"), self.target)

    def test_unavailable_remote(self):
        self.git("-C", "app", "remote", "set-url", "origin", str(self.lab / "missing"))
        self.assertEqual(self.remote("check", self.target, self.before, ok=False), "STOP refs")
        self.assertNotIn("image tag", (self.lab / "calls").read_text())

    def test_invalid_target_sha(self):
        self.assertEqual(self.remote("check", "bad", self.before, ok=False), "STOP arguments")
        self.assertFalse((self.lab / "calls").exists())

    def test_conflict(self):
        self.git("-C", "source", "switch", "-c", "side", self.before)
        side = self.commit("side")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("-C", "source", "merge-base", "--is-ancestor", side, self.target)

    def test_dirty(self):
        (self.app / "version").write_text("local")
        self.assertEqual(self.remote("check", self.target, self.before, ok=False), "STOP checkout")

    def test_changed_settings(self):
        self.env["fault"] = "changed"
        self.assertEqual(self.remote("check", self.target, self.before, ok=False), "STOP compose")

    def test_deploy_rechecks_container(self):
        args = self.publish()
        args[3] = "0" * 64
        self.assertEqual(self.remote(*args, ok=False), "STOP state-changed")
        self.assertNotIn("build bot", (self.lab / "calls").read_text())

    def test_legacy_library(self):
        (self.lab / "vault/books").mkdir()
        self.assertEqual(self.remote("check", self.target, self.before, ok=False), "STOP compose")

    def test_build(self):
        self.failure("build", "STOP build", 0)

    def test_tests(self):
        self.failure("tests", "STOP smoke", 0)

    def test_ref_change(self):
        self.failure("race", "STOP before-switch", 0)

    def test_switch(self):
        self.failure("switch", "ROLLED_BACK switch", 2)

    def test_menu(self):
        self.failure("menu", "ROLLED_BACK health", 2)

    def test_polling_conflict(self):
        self.failure("conflict", "ROLLED_BACK health", 2)

    def test_unconfirmed_rollback(self):
        self.failure("both", "ROLLBACK_FAILED health", 2)

    def failure(self, fault, expected, switches):
        self.env["fault"] = fault
        output = self.remote(*self.publish(), ok=False)
        self.assertIn(expected, output)
        self.assertIn(self.old, (self.lab / "live").read_text())
        self.assertEqual(self.old, (self.lab / "ucho-bot").read_text().strip())
        self.assertEqual((self.lab / "calls").read_text().count("up -d"), switches)
        self.assertEqual(self.git("-C", "origin", "rev-parse", "stable"), self.target)


if __name__ == "__main__":
    unittest.main()

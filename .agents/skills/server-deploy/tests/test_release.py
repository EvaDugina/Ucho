"""Автономные проверки через Docker с Bash и Git. Все ветки и контейнеры тестовые."""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "scripts" / "remote.sh"
COMPOSE = (PACKAGE.parents[4] / "docker-compose.yml").read_text(encoding="utf-8")
FIXTURES = Path(__file__).parent / "fixtures"
LEGACY = (FIXTURES / "legacy.yml").read_text(encoding="utf-8")
KEYS = (FIXTURES / "keys.yml").read_text(encoding="utf-8")

# Состояние Docker вынесено из репозитория, чтобы проверить и защиту грязной копии.
DOCKER = r"""#!/bin/bash
set -eu
cd "$LAB"
echo "$*" >>calls
echo fake-private-message >&2
read -r id image status < live
case "$*" in
    "container inspect "*)
        if [[ $4 == *'println .Source'* && $4 != *Destination* ]]; then
            echo "$LAB/vault"
            exit
        fi
        case "$4" in
            *working_dir*) echo "$LAB/app";;
            *config_files*) echo "$LAB/app/docker-compose.yml,$LAB/compose.server.yml";;
            '{{.Config.User}}') echo "$account";;
            '{{.Config.Hostname}}') echo "${id:0:12}";;
            '{{json .Config.Cmd}}') echo '["python","-m","bot.main","--reserve"]';;
            *config-hash*)
                if [[ -f mounted || ( $fault == drift && $image == "$new" ) ]]; then
                    echo "$updated"
                else
                    echo "$config"
                fi;;
            *compose.project*Config.Image*) echo "ucho bot ucho-bot";;
            *compose.project*) echo ucho;;
            *NetworkMode*) echo 'ucho_default 0';;
            *Mounts*)
                echo "bind $LAB/app/.logs /app/.logs true"
                echo "bind $LAB/vault /vault true"
                echo "bind $LAB/backups /backups true"
                if [[ -f mounted ]]; then
                    echo "volume $(cat mounted) /group-keys true"
                fi
                if [[ $fault == extra ]]; then echo "bind /tmp /other true"; fi;;
            '{{.Id}} {{.Image}} {{.State.Status}}') echo "$id $image $status";;
            '{{.Image}} {{.State.Status}}') echo "$image $status";;
            '{{.Id}} {{.State.Status}} {{.State.StartedAt}}') echo "$id $status start";;
            '{{.State.StartedAt}}') echo start;;
            '{{.Created}}') if [[ $fault == changed ]]; then echo yesterday; else echo tomorrow; fi;;
            '{{.Id}}') echo "$id";;
            '{{.Image}}') echo "$image";;
            '{{.State.Status}}') echo "$status";;
            '{{.State.ExitCode}} {{.State.OOMKilled}}')
                if [[ $fault == killed ]]; then echo '137 true'; else echo '0 false'; fi;;
            *) exit 44;;
        esac;;
    'container ls -q --no-trunc')
        if [[ $status == running ]]; then echo "$id"; fi
        if [[ $fault == writer_before || ( $fault == writer_late && -f taken ) ]]; then echo "$config"; fi;;
    'container ls -aq '*'name=^/ucho-cutover-'*)
        if [[ -f helper ]]; then echo "$next"; fi;;
    'container ls -aq --filter ancestor='*)
        if [[ -f "used-${5#ancestor=}" ]]; then echo "$next"; fi;;
    'container ls '*) echo "$id";;
    'stop '*)
        if [[ $image == "$old" ]]; then
            [[ $2 == --time && $3 == 30 ]]
            shift 2
        fi
        [[ $2 == "$id" && $status == running ]]
        if [[ $image == "$new" ]]; then
            [[ $fault != stop_failed ]]
        else
            [[ $fault != stop_refused && $image == "$old" ]]
            if [[ $fault == hangup ]]; then kill -HUP "$PPID"; fi
        fi
        echo "$id $image exited" > live
        [[ $fault != lost_stop ]];;
    'update --restart='*)
        [[ $3 == "$id" && $image == "$reserve" ]];;
    'start '*)
        if [[ $image == "$reserve" ]]; then
            [[ $status == created && $fault != reserve_failed ]]
            echo "$id $image running" >live
            exit
        fi
        [[ $2 == "$id" && $image == "$old" && $status == exited && $fault != start_failed ]]
        echo "$id $image running" >live;;
    'volume ls --filter name=^ucho_group-keys$ --format {{.Name}}')
        if [[ -f volume ]]; then echo ucho_group-keys; fi;;
    'volume inspect '*)
        [[ ${!#} == ucho_group-keys ]]
        cat volume;;
    'image ls -q --no-trunc --filter reference=ucho-bot:rollback-*')
        for meta in meta-sha256:*; do
            if [[ -f $meta ]]; then echo "${meta#meta-}"; fi
        done;;
    'image rm --no-prune '*)
        [[ $fault != rm_failed ]]
        echo "${*:4}" >>removed;;
    'image inspect '*)
        if [[ $4 == *RepoTags* ]]; then
            cat "meta-$5"
            exit
        fi
        if [[ $4 == *org.ucho.overlay* ]]; then
            [[ $fault != wrong_overlay ]]
            if [[ $fault == auto ]]; then git -C source rev-parse HEAD^{tree}; else git -C app rev-parse HEAD^{tree}; fi
            exit
        fi
        if [[ $4 == *Config.Cmd* ]]; then
            echo '["python","-m","bot.main","--reserve"]'
            exit
        fi
        if [[ $4 == *org.ucho.reserve* ]]; then
            if [[ $5 == "$reserve" ]]; then echo ae89d93ab4335a9084511da14146b69d217af233; fi
            exit
        fi
        if [[ $4 == *org.ucho.recovery* ]]; then
            case "$5" in
                "$old") [[ $fault != unmarked ]] || exit 1; echo "$old_contract";;
                "$new") [[ $fault != unmarked_new ]] || exit 1; echo "$new_contract";;
                "$reserve") echo 3;;
                *) exit 46;;
            esac
            exit
        fi
        case "$5" in
            ucho-bot:stable-bd463ce*) [[ $fault != wrong_old ]]; echo "$old";;
            ucho-bot:reserve-*) [[ $fault != no_reserve ]]; echo "$reserve";;
            sha256:*) echo "$5";;
            *) cat "$5";;
        esac;;
    'image tag '*)
        if [[ $fault == tag_error && $3 == "$new" ]]; then exit 1; fi
        if [[ $3 == sha256:* ]]; then echo "$3" > "$4"; else cat "$3" > "$4"; fi;;
    'compose -p ucho -f docker-compose.yml -f ../compose.server.yml '*)
        [[ $VAULT_HOST_PATH == "$LAB/vault" && $BACKUP_HOST_PATH == "$LAB/backups" ]]
        shift 7
        case "$*" in
            'config --no-env-resolution') echo "    user: $account";;
            'create --no-build --pull never --force-recreate bot')
                [[ $status == exited && $(cat ucho-bot) == "$reserve" ]]
                echo "$next $reserve created" >live;;
            'config --services') echo bot;;
            'config --images') echo ucho-bot;;
            'config --volumes')
                if grep -q '^  group-keys:' app/docker-compose.yml; then echo group-keys; fi;;
            'ps -q bot') if [[ $status == running ]]; then echo "$id"; fi;;
            'ps -aq bot') echo "$id";;
            '-f - build bot')
                grep -q 'image: ucho-bot:candidate' || exit 47
                [[ $(cat "ucho-bot:rollback-${old#sha256:}") == "$old" ]]
                [[ $fault != build ]]
                echo "$new" > ucho-bot:candidate;;
            'up -d --no-deps --no-build --pull never --force-recreate bot')
                [[ $status == exited ]]
                image=$(cat ucho-bot)
                if grep -q '^  group-keys:' app/docker-compose.yml; then
                    if [[ ! -f volume ]]; then echo "local local plain ucho group-keys first" >volume; fi
                    [[ $fault != before_recreate ]]
                    echo ucho_group-keys >mounted
                    if [[ $fault == wrong_mount && $image == "$new" ]]; then echo other >mounted; fi
                fi
                echo "$next $image running" >live
                [[ $fault != switch || $image != "$new" ]];;
            *) exit 45;;
        esac;;
    'run --rm --pull never --network none '*)
        if [[ $* != *" pytest "* ]]; then [[ $* == *"--user $account "* ]]; fi
        if [[ $* == *'command -v timeout'* ]]; then
            [[ $status == running && $fault != copies_denied ]]
            exit
        fi
        if [[ $* == *'python -m deploy.transfer '* ]]; then
            [[ $status == exited && -f taken && $* == *'dst=/source,readonly'* ]]
            if [[ -f volume ]]; then [[ $* == *'src=ucho_group-keys,dst=/group-keys,readonly'* ]]; fi
            if [[ $* == *'transfer digest '* ]]; then
                [[ $fault != key_rotated ]] || { echo "$updated"; exit; }
                echo "$config"
            else
                echo "PACK data YQ=="
                [[ $fault != disconnect ]] || exit 1
                echo "PACK keys Yg=="
                echo "SEALED $config $updated $config"
            fi
            exit
        fi
        if [[ $* == *'python -m deploy.cutover '* ]]; then
            [[ $status == exited && $image == "$old" && $* != *volumes-from* && $* != *group-keys* ]]
            [[ $* == *"src=$LAB/vault,dst=/vault,readonly"* && $* == *"src=$LAB/backups/cutover,dst=/cutover"* ]]
            if [[ $* == *' --confirm '* ]]; then
                [[ $* == *'dst=/cutover,readonly'* && -f taken && $fault != changed_source ]]
                [[ $* == *" --confirm backup-20261227T130000000000Z $config $updated" ]]
                echo OK
                exit
            fi
            touch taken
            case "$fault" in
                snapshot_failed|start_failed) exit 1;;
                leaked_helper) touch helper; exit 124;;
                snapshot_timeout) exit 124;;
                changed_id) echo "$next $image exited" >live;;
                switched_keys) echo "local local plain ucho group-keys second" >volume;;
                restarted) echo "$id $image running" >live;;
                invalid_snapshot) echo "garbage"; exit;;
            esac
            echo "backup-20261227T130000000000Z $config $updated 8 4096"
            exit
        fi
        if [[ $* == *deploy.check_rollback* ]]; then
            if [[ $old_contract == 3 && $* == *"$old python -m deploy.check_rollback --select 3" ]]; then
                [[ $status == exited && $* == *"src=$LAB/vault,dst=/vault,readonly "* ]]
                echo previous
                exit
            fi
            if [[ $* == *"$reserve python -m deploy.check_rollback --select 3" ]]; then
                [[ $status == exited && $fault != reserve_declined ]]
                echo previous
                exit
            fi
            [[ $* == *"src=$LAB/vault,dst=/vault,readonly $new python -m deploy.check_rollback --select $old_contract" && $status == exited && ! -f pending && $fault != unreadable ]]
            if [[ $fault == reserve* ]]; then echo reserve; else echo previous; fi
            exit
        fi
        if [[ $* == *"--volumes-from "*"python -m deploy.check_storage $account" ]]; then
            [[ $fault != storage_denied ]]
            exit
        fi
        [[ $* == *"$new pytest "*"tests/smoke" && $fault != tests ]]
        if [[ $fault == race ]]; then git -C origin update-ref refs/heads/master "$before"; fi
        if [[ $fault == lost_tag ]]; then git -C origin update-ref -d refs/tags/0.1.0; fi
        if [[ $fault == override ]]; then touch compose.server.yml; fi
        if [[ $fault == replace ]]; then echo "local local plain ucho group-keys replaced" >volume; fi;;
    'exec '*' awk '*)
        if [[ $fault == other_uid ]]; then echo 0:0; else echo "$account"; fi;;
    'exec '*' sh -ec '*)
        [[ $2 == "$id" && -f mounted && $fault != keys_denied ]]
        [[ $5 == 'test -d /group-keys && test -r /group-keys && test -w /group-keys && test -x /group-keys' ]];;
    'exec -i '*' python -m deploy.patch_notes '*)
        [[ $3 == "$id" && $image == "$new" && $(cat "ucho-bot:stable-$7") == "$new" ]]
        cat > "notes-$7"
        [[ $fault != notify ]];;
    'exec '*)
        [[ $* == *'python -m deploy.verify_menu' ]]
        if [[ $image == "$new" && $fault == pending ]]; then touch pending; exit 1; fi
        [[ ! $fault =~ ^(stop_failed|unmarked|unmarked_new|unreadable)$ ]]
        if [[ $image == "$new" && ( $fault == reserve* || $fault == wrong_old ) ]]; then exit 1; fi
        [[ $fault != both && ( $fault != menu || $image != "$new" ) ]];;
    'logs '*)
        if [[ $image == "$reserve" ]]; then echo 'reserve ready maintenance=True'; fi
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
            old_contract="2", new_contract="3", account="1000:1000", reserve="sha256:" + "7"*64,
            old=self.old, new=self.new, config="c" * 64, updated="f" * 64, next="d" * 64, fault="",
        )
        self.git("init", "--bare", "origin")
        self.git("init", "-b", "master", "source")
        self.git("-C", "source", "remote", "add", "origin", str(self.lab / "origin"))
        (self.lab / "source/docker-compose.yml").write_text(LEGACY)
        self.before = self.commit("before")
        self.env["before"] = self.before
        self.git("-C", "source", "push", "origin", "master", "master:stable")
        self.git("clone", "-b", "stable", "origin", "app")
        self.target = self.commit("target")
        self.git("-C", "source", "push", "origin", "master")
        (self.app / ".git/info/exclude").write_text(".env\n")
        for file in ("app/.env", "compose.server.yml"):
            (self.lab / file).touch()
        for folder in ("app/.logs", "vault", "backups", "backups/cutover", "cutover-control"):
            (self.lab / folder).mkdir(mode=0o700)
        (self.lab / "live").write_text(f"{'e'*64} {self.old} running\n")
        (self.lab / "ucho-bot").write_text(self.old + "\n")
        self.stub("git", """#!/bin/bash
if [[ $* == 'remote get-url --all origin' ]]; then echo https://github.com/EvaDugina/Ucho.git
else exec /usr/bin/git "$@"; fi
""")
        self.stub("docker", DOCKER)
        self.stub("sleep", '#!/bin/bash\nif [[ $1 == 1 ]]; then /bin/sleep 0.01; fi\n')

    def stub(self, name, text):
        path = self.lab / name
        path.write_text(text)
        path.chmod(0o700)

    def git(self, *args):
        cmd = ["/usr/bin/git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
        return subprocess.run(cmd + list(args), env=self.env, cwd=self.lab, check=True,
                              text=True, capture_output=True).stdout.strip()

    def commit(self, label):
        (self.lab / "source/version").write_text(label)
        self.git("-C", "source", "add", ".")
        self.git("-C", "source", "commit", "-m", label)
        return self.git("-C", "source", "rev-parse", "HEAD")

    def update_compose(self, content=COMPOSE):
        (self.lab / "source/docker-compose.yml").write_text(content)
        self.target = self.commit("compose")
        self.git("-C", "source", "push", "origin", "master")

    def remote(self, *args, ok=True):
        # Оператор отвечает по независимому каналу. Пакет по-прежнему целиком идёт в stdin.
        package = PACKAGE.read_text()
        if self.env["fault"] == "no_receipt":
            package = package.replace("SECONDS + 300", "SECONDS + 2")
        elif self.env["fault"] == "no_arm":
            package = package.replace("SECONDS + 120", "SECONDS + 2")
        with subprocess.Popen(["timeout", "-k", "3", "16", "bash", "-s", "--", *args], cwd=self.lab,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              env=self.env, text=True) as proc:
            proc.stdin.write(package)
            proc.stdin.close()
            lines = []
            for line in proc.stdout:
                lines.append(line)
                if line.startswith("SNAPSHOT "):
                    snapshot = line.split()
                elif line.startswith("SEALED "):
                    self.acknowledge(snapshot + line.split()[1:])
                elif line.startswith("ARM "):
                    self.acknowledge(line.split())
            result = "".join(lines)
            self.assertNotIn("fake-private-message", result)
            proc.wait()
            # 124 также возвращает штатный тайм-аут помощника после успешного возврата.
            if self.env["fault"] not in {"snapshot_timeout", "leaked_helper"}:
                self.assertNotEqual(proc.returncode, 124, result)
            self.assertEqual(proc.returncode == 0, ok, result)
            return result.strip()

    def acknowledge(self, fields):
        kind, attempt, *rest = fields
        self.assertRegex(attempt, r"^[a-f0-9]{32}$")
        fault = self.env["fault"]
        if kind == "ARM":
            suffix = "arm"
            self.assertEqual(len(rest), 3)
            self.assertIn("running", (self.lab / "live").read_text())
            if fault == "no_arm":
                return
        else:
            suffix = "stored"
            self.assertEqual(len(rest), 10)
            self.assertIn("exited", (self.lab / "live").read_text())
            rest = rest[:5] + rest[-3:]
            if fault == "no_receipt":
                return
            if fault == "stale_receipt":
                rest[-1] = "3" * 64
            if fault == "wrong_keys":
                rest[2] = "none"
        if fault == "auto":
            self.guard(suffix, attempt, *rest[2:])
            return
        path = self.lab / "cutover-control" / f"{attempt}.{suffix}"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(" ".join([attempt, *rest]) + "\n")
        tmp.chmod(0o644 if fault == "bad_arm" else 0o600)
        tmp.rename(path)

    def publish(self, *, stable=None):
        pin = self.lab / "cutover-control" / (self.target + ".reserve")
        pin.write_text(self.target + " " + self.env["reserve"] + "\n")
        pin.chmod(0o600)
        stable = stable or self.before
        response = self.remote("check", self.target, stable).split()
        self.assertEqual(response[0], "READY")
        if stable == self.before:
            self.assertEqual(response[1], self.before)
        self.git("-C", "source", "merge-base", "--is-ancestor", stable, self.target)
        # Воспроизводим локальную публикацию из SKILL.md на изолированном origin.
        lines = self.git("-C", "source", "ls-remote", "--tags", "origin").splitlines()
        refs = {ref: sha for sha, ref in (line.split() for line in lines)}
        versions = [ref.removeprefix("refs/tags/") for ref in refs
                    if re.fullmatch(r"refs/tags/(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", ref)]
        matching = [v for v in versions if refs.get(f"refs/tags/{v}^{{}}") == self.target]
        updates = [] if stable == self.target else [self.target + ":refs/heads/stable"]
        if matching:
            version, = matching
            tag = refs["refs/tags/" + version]
        else:
            major, minor, _ = max((tuple(map(int, v.split("."))) for v in versions), default=(0, 0, 0))
            version = f"{major}.{minor + 1}.0"
            ref = "refs/tags/" + version
            self.git("-C", "source", "tag", "-a", version, self.target, "-m", "Яблонная " + version)
            tag = self.git("-C", "source", "rev-parse", "--verify", ref)
            self.assertEqual(self.git("-C", "source", "cat-file", "-t", tag), "tag")
            self.assertEqual(self.git("-C", "source", "rev-parse", ref + "^{commit}"), self.target)
            updates.append(tag + ":" + ref)
        if updates:
            self.git("-C", "source", "push", "--atomic", "--no-follow-tags", "--recurse-submodules=no",
                     "origin", *updates)
        return ["deploy", self.target, *response[1:], "f"*844, version, tag]

    def rollback_image(self, digit, created, *extra, used=False, legacy=False):
        digest = digit * 64
        image = "sha256:" + digest
        tags = ["ucho-bot:rollback-" + (digest[:7] if legacy else digest), *extra]
        (self.lab / ("meta-" + image)).write_text(" ".join([created, *tags]) + " \n")
        for tag in tags:
            (self.lab / tag).write_text(image + "\n")
        if used:
            (self.lab / ("used-" + image)).touch()

    def test_rotate_after_live_only(self):
        # Предыдущая сборка старше остальных. Даты в разных часовых поясах.
        self.rollback_image("a", "2026-11-01T00:00:00Z")
        self.rollback_image("1", "2026-12-01T10:00:00Z")
        self.rollback_image("2", "2026-12-01T09:00:00Z")
        stable = "ucho-bot:stable-" + "3" * 40
        self.rollback_image("3", "2026-12-01T11:00:00+03:00", stable)
        self.rollback_image("4", "2026-11-25T00:00:00Z", legacy=True)
        self.rollback_image("5", "2026-11-24T00:00:00Z", used=True)
        self.rollback_image("6", "2026-12-02T00:00:00Z", "ucho-bot:reserve-" + "6" * 40)
        self.rollback_image("7", "2026-11-23T00:00:00Z", "another-app:latest")
        self.rollback_image("b", "2026-10-01T00:00:00Z")
        args = self.publish()
        self.assertNotIn("image ls ", (self.lab / "calls").read_text())
        output = self.remote(*args)
        self.assertIn("LIVE ", output)
        self.assertNotIn("WARN image-retention", output)
        self.assertEqual((self.lab / "removed").read_text().splitlines(), [
            "ucho-bot:rollback-" + "3" * 64 + " " + stable, "ucho-bot:rollback-4444444",
        ])
        before = (self.lab / "calls").read_text().count("image ls ")
        self.assertIn("CURRENT ", self.remote(*self.publish(stable=self.target)))
        self.assertEqual(before, (self.lab / "calls").read_text().count("image ls "))

    def test_rotation_failure_keeps_live_release(self):
        for n in "1234":
            self.rollback_image(n, f"2026-12-0{n}T00:00:00Z")
        self.env["fault"] = "rm_failed"
        result = self.remote(*self.publish())
        self.assertIn("LIVE ", result)
        self.assertIn("WARN image-retention", result)
        self.assertIn(self.new + " running", (self.lab / "live").read_text())

    def test_rotation_refuses_reassigned_tag(self):
        for n in "1234":
            self.rollback_image(n, f"2026-12-0{n}T00:00:00Z")
        (self.lab / ("ucho-bot:rollback-" + "1" * 64)).write_text(self.new)
        self.assertIn("WARN image-retention", self.remote(*self.publish()))
        self.assertFalse((self.lab / "removed").exists())

    def test_no_rotation_after_failed_release(self):
        self.env["fault"] = "menu"
        self.assertIn("ROLLED_BACK ", self.remote(*self.publish(), ok=False))
        self.assertNotIn("image ls ", (self.lab / "calls").read_text())

    def test_continuous_stop_and_final_gate(self):
        args = self.publish()
        self.assertNotIn("stop ", (self.lab / "calls").read_text())
        output = self.remote(*args)
        self.assertRegex(output, r"(?s)TESTED .*ARM .*SNAPSHOT .*VERIFIED_SNAPSHOT .*LIVE ")
        self.assertNotIn("\nstart ", (self.lab / "calls").read_text())
        calls = (self.lab / "calls").read_text().splitlines()

        def position(item):
            return next(n for n, line in enumerate(calls) if item in line)

        self.assertLess(position("tests/smoke"), position("stop "))
        self.assertLess(position("stop "), position("python -m deploy.cutover"))
        self.assertLess(position("python -m deploy.cutover"), position("--confirm"))
        self.assertLess(position("--confirm"), position("up -d"))
        self.assertEqual(sum("stop " in line for line in calls), 1)
        self.assertIn("CURRENT ", self.remote(*self.publish(stable=self.target)))
        self.assertEqual((self.lab / "calls").read_text().count("stop "), 1)

    def test_refuse_before_stop(self):
        args = self.publish()
        for fault, stage in (("bad_arm", "backup-ready"), ("writer_before", "before-stop"),
                             ("copies_denied", "backup-ready")):
            with self.subTest(fault=fault):
                self.env["fault"] = fault
                self.assertIn("STOP " + stage, self.remote(*args, ok=False))
                args = self.publish(stable=self.target)
        self.assertNotIn("stop ", (self.lab / "calls").read_text())
        self.assertIn("running", (self.lab / "live").read_text())

    def test_arm_timeout_keeps_bot_running(self):
        self.failure("no_arm", "STOP backup-ready", 0)
        self.assertNotIn("\nstop ", (self.lab / "calls").read_text())
        self.assertIn("running", (self.lab / "live").read_text())

    def test_refused_stop_keeps_same_process(self):
        self.failure("stop_refused", "ROLLED_BACK stop-original", 0)
        calls = (self.lab / "calls").read_text()
        self.assertNotIn("\nstart ", calls)
        self.assertNotIn("deploy.cutover", calls)

    def test_stop_response_lost(self):
        self.failure("lost_stop", "ROLLED_BACK stop-original", 0)
        self.assertIn("running", (self.lab / "live").read_text())
        self.assertNotIn("deploy.cutover", (self.lab / "calls").read_text())

    def test_failed_candidate_tag_restores_original(self):
        self.failure("tag_error", "ROLLED_BACK switch", 0)
        self.assertIn("running", (self.lab / "live").read_text())

    def test_unclean_stop_prevents_copy(self):
        self.failure("killed", "ROLLED_BACK stop-original", 0)
        self.assertNotIn("deploy.cutover", (self.lab / "calls").read_text())

    def test_failed_snapshot_and_retry(self):
        args = self.publish()
        attempts = set()
        for fault, stage in (("snapshot_failed", "snapshot"), ("invalid_snapshot", "snapshot"),
                             ("snapshot_timeout", "snapshot"), ("stale_receipt", "archive"),
                             ("changed_source", "final-check"), ("no_receipt", "archive")):
            with self.subTest(fault=fault):
                self.env["fault"] = fault
                output = self.remote(*args, ok=False)
                self.assertIn("ROLLED_BACK " + stage, output)
                self.assertNotIn("VERIFIED_SNAPSHOT", output)
                args = self.publish(stable=self.target)
                attempts.add(output.split("ARM ")[1].split()[0])
                self.assertEqual((self.lab / "live").read_text(), f"{'e'*64} {self.old} running\n")
        calls = (self.lab / "calls").read_text()
        self.assertEqual(len(attempts), 6)
        self.assertNotIn("up -d", calls)
        self.assertEqual(calls.count("\nstart " + "e"*64), 6)
        self.env["fault"] = ""
        output = self.remote(*args)
        self.assertIn("LIVE ", output)
        self.assertNotIn(output.split("ARM ")[1].split()[0], attempts)

    def guard(self, action, *fields, fail=False):
        # Как в Start-UchoProtocol, передаём stdin с LF и для Windows-архива Git.
        payload = PACKAGE.with_name("guard.sh").read_text(encoding="utf-8")
        process = subprocess.run(["bash", "-s", "--", action, self.target, "e"*64, *fields],
                                 cwd=self.lab, env=self.env, input=payload,
                                 text=True, capture_output=True, timeout=5)
        self.assertEqual(process.returncode == 0, not fail, action)
        return process.stdout.strip()

    def test_automatic_receipts(self):
        self.env["fault"] = "auto"
        self.assertRegex(self.guard("size"), r"^SIZE [0-9]+$")
        tree = self.git("-C", "source", "rev-parse", "HEAD^{tree}")
        self.guard("pin", "0"*40, "7"*64, fail=True)
        self.guard("pin", tree, "7"*64)
        pin = self.lab / "cutover-control" / (self.target + ".reserve")
        self.assertEqual(pin.read_text(), f"{self.target} {self.env['reserve']}\n")
        self.assertEqual(pin.stat().st_mode & 0o777, 0o600)
        self.guard("pin", tree, "7"*64)
        self.assertIn("LIVE ", self.remote(*self.publish()))
        self.assertEqual(len(list(pin.parent.glob("*.stored"))), 1)

    def test_backup_transport(self):
        args = self.publish()
        for fault, stage in (("disconnect", "archive"), ("key_rotated", "final-check")):
            self.env["fault"] = fault
            output = self.remote(*args, ok=False)
            self.assertIn("ROLLED_BACK " + stage, output)
            self.assertNotIn("VERIFIED_SNAPSHOT", output)
            args = self.publish(stable=self.target)
        self.assertNotIn("up -d", (self.lab / "calls").read_text())

    def test_bad_key_receipt(self):
        self.update_compose(KEYS)
        self.remote(*self.publish())
        self.before = self.target
        self.env.update(old=self.new, new="sha256:" + "9" * 64, fault="wrong_keys")
        self.update_compose()
        self.assertIn("ROLLED_BACK archive", self.remote(*self.publish(), ok=False))

    def test_never_resume_an_unknown_original(self):
        args = self.publish()
        for fault in ("changed_id", "writer_late", "leaked_helper", "switched_keys"):
            with self.subTest(fault=fault):
                self.env["fault"] = fault
                self.assertIn("ROLLBACK_BLOCKED", self.remote(*args, ok=False))
                (self.lab / "live").write_text(f"{'e'*64} {self.old} running\n")
                for marker in ("helper", "taken", "volume"):
                    (self.lab / marker).unlink(missing_ok=True)
                args = self.publish(stable=self.target)
        calls = (self.lab / "calls").read_text()
        self.assertNotIn("up -d", calls)
        self.assertNotIn("\nstart ", calls)

    def test_restarted_writer_blocks_switch(self):
        self.failure("restarted", "ROLLED_BACK snapshot", 0)
        self.assertNotIn("\nstart ", (self.lab / "calls").read_text())

    def test_start_old_failed(self):
        self.failure("start_failed", "ROLLBACK_FAILED snapshot", 0)
        self.assertIn("exited", (self.lab / "live").read_text())

    def test_ssh_hangup_before_snapshot_does_not_skip_guard(self):
        self.env["fault"] = "hangup"
        self.assertIn("VERIFIED_SNAPSHOT", self.remote(*self.publish()))
        self.assertEqual((self.lab / "calls").read_text().count("up -d"), 1)

    def test_release_and_current(self):
        output = self.remote(*self.publish())
        self.assertIn("NOTES SENT\nLIVE " + self.target, output)
        self.assertEqual((self.lab / f"notes-{self.target}").read_bytes(), b"target\0\n")
        self.assertIn("CURRENT ", self.remote(*self.publish(stable=self.target)))
        self.assertEqual(self.git("-C", "origin", "tag"), "0.1.0")
        calls = (self.lab / "calls").read_text()
        self.assertEqual(calls.count("up -d"), 1)
        self.assertEqual(calls.count("deploy.patch_notes"), 1)

    def test_tag_uses_published_commit_and_numeric_version(self):
        for version in ("0.9.0", "0.10.1", "preview"):
            self.git("-C", "source", "tag", "-a", version, self.before, "-m", version)
            self.git("-C", "source", "push", "origin", "refs/tags/" + version)
        local = self.commit("не опубликован")
        args = self.publish()
        self.assertEqual(args[-2], "0.11.0")
        self.assertEqual(self.git("-C", "origin", "rev-parse", "0.11.0^{commit}"), self.target)
        self.assertEqual(self.git("-C", "source", "rev-parse", "HEAD"), local)
        self.assertIn("LIVE ", self.remote(*args))

    def test_missing_wrong_or_lightweight_tag_stops_before_fetch(self):
        args = self.publish()
        self.assertEqual(self.remote(*args[:-2], ok=False), "STOP arguments")
        self.assertEqual(self.remote(*args[:-2], "0.*.0", args[-1], ok=False), "STOP arguments")
        self.assertEqual(self.remote(*args[:-2], "0.2.0", args[-1], ok=False), "STOP refs")
        self.assertEqual(self.remote(*args[:-1], "1" * 40, ok=False), "STOP refs")
        self.git("-C", "origin", "tag", "0.3.0", self.target)
        self.assertEqual(self.remote(*args[:-2], "0.3.0", self.target, ok=False), "STOP refs")
        self.git("-C", "origin", "tag", "-a", "0.4.0", self.before, "-m", "old")
        old = self.git("-C", "origin", "rev-parse", "refs/tags/0.4.0")
        self.assertEqual(self.remote(*args[:-2], "0.4.0", old, ok=False), "STOP refs")
        self.assertEqual(self.git("-C", "app", "rev-parse", "HEAD"), self.before)
        self.assertNotIn("image tag", (self.lab / "calls").read_text())

    def test_tag_disappears_before_switch(self):
        self.failure("lost_tag", "STOP before-switch", 0)

    def test_atomic_push_rejects_tag_collision_without_moving_stable(self):
        self.git("-C", "origin", "tag", "-a", "0.1.0", self.before, "-m", "reserved")
        self.git("-C", "source", "tag", "-a", "0.1.0", self.target, "-m", "collision")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("-C", "source", "push", "--atomic", "--no-follow-tags", "--recurse-submodules=no",
                     "origin", self.target + ":refs/heads/stable", "refs/tags/0.1.0:refs/tags/0.1.0")
        self.assertEqual(self.git("-C", "origin", "rev-parse", "stable"), self.before)
        self.assertEqual(self.git("-C", "origin", "rev-parse", "0.1.0^{commit}"), self.before)

    def test_notes_use_only_subject_and_selected_trailers(self):
        self.target = self.commit("feat(chat): заголовок\n\nСлужебный текст\n\n"
                                  "Patch-note: Появились ответы.\nPatch-note: Добавлены кнопки.")
        self.git("-C", "source", "push", "origin", "master")
        output = self.remote(*self.publish())
        self.assertIn("NOTES SENT", output)
        self.assertNotIn("Появились", output)
        self.assertEqual((self.lab / f"notes-{self.target}").read_text(),
                         "feat(chat): заголовок\0Появились ответы.\0Добавлены кнопки.\ntarget\0\n")

    def test_unconfirmed_notes_do_not_rollback_or_retry(self):
        self.env["fault"] = "notify"
        output = self.remote(*self.publish())
        self.assertIn("NOTES UNCONFIRMED\nLIVE " + self.target, output)
        self.assertIn(self.new, (self.lab / "live").read_text())
        self.assertEqual(self.git("-C", "app", "rev-parse", "refs/ucho/live"), self.target)
        self.assertEqual((self.lab / "calls").read_text().count("deploy.patch_notes"), 1)

    def test_notes_include_changes_since_before_rollback(self):
        self.failure("menu", "ROLLED_BACK health", 2)
        self.env["fault"] = ""
        self.before = self.target
        self.target = self.commit("fix: исправили запуск")
        self.git("-C", "source", "push", "origin", "master")
        self.assertIn("NOTES SENT", self.remote(*self.publish()))
        self.assertEqual((self.lab / f"notes-{self.target}").read_text(),
                         "fix: исправили запуск\0\ntarget\0\n")

    def test_update_script_preserves_range_and_does_not_reuse_old_changes(self):
        # Обычный update.sh использует тот же Git, но выполняет скрипт заново
        # после fast-forward. Всё происходит в отдельном тестовом репозитории.
        self.target = self.commit("fix: настроили меню")
        self.git("-C", "source", "push", "origin", "master:stable")
        library = (PACKAGE.parents[4] / "deploy/lib.sh").read_text()
        script = """
APP_DIR=$PWD
BRANCH=stable
compose_cmd() { cat > "$LAB/notes-$run"; }
sync_release_branch
UCHO_UPDATE_REEXECED=1
sync_release_branch
run=first
notify_owner
run=repeat
notify_owner
"""
        subprocess.run(["bash", "-euo", "pipefail"], input=library + script,
                       cwd=self.app, env=self.env, text=True, check=True, capture_output=True)
        self.assertEqual((self.lab / "notes-first").read_text(),
                         "fix: настроили меню\0\ntarget\0\n")
        self.assertEqual((self.lab / "notes-repeat").read_bytes(), b"")

    def test_equal_branches_with_old_server(self):
        self.git("-C", "source", "push", "origin", "master:stable")
        args = self.publish(stable=self.target)
        self.assertEqual(self.git("-C", "app", "rev-parse", "HEAD"), self.before)
        self.assertEqual(self.git("-C", "origin", "rev-parse", "0.1.0^{commit}"), self.target)
        self.assertIn("LIVE " + self.target, self.remote(*args))
        self.assertEqual(self.git("-C", "app", "rev-parse", "HEAD"), self.target)

    def test_group_keys_and_next_release(self):
        self.update_compose()
        self.assertIn("LIVE " + self.target, self.remote(*self.publish()))
        self.assertEqual((self.lab / "mounted").read_text().strip(), "ucho_group-keys")
        self.assertIn("CURRENT ", self.remote(*self.publish(stable=self.target)))
        self.assertEqual((self.lab / "calls").read_text().count("up -d"), 1)
        self.before = self.target
        self.env["old"] = self.new
        self.env["new"] = "sha256:" + "9" * 64
        self.target = self.commit("next")
        self.git("-C", "source", "push", "origin", "master")
        self.assertIn("LIVE " + self.target, self.remote(*self.publish()))
        self.assertEqual(self.git("-C", "origin", "tag"), "0.1.0\n0.2.0")
        self.assertEqual((self.lab / f"notes-{self.target}").read_bytes(), b"next\0\n")
        self.assertIn("first", (self.lab / "volume").read_text())

    def test_build_arg_transition_keeps_volume_and_disallows_reverse(self):
        self.update_compose(KEYS)
        self.assertIn("LIVE ", self.remote(*self.publish()))
        before = (self.lab / "volume").read_text()
        self.before = self.target
        self.env.update(old=self.new, new="sha256:" + "9" * 64)
        self.update_compose()
        self.assertIn("LIVE ", self.remote(*self.publish()))
        self.assertIn("CURRENT ", self.remote(*self.publish(stable=self.target)))
        self.assertEqual((self.lab / "volume").read_text(), before)
        self.before = self.target
        self.update_compose(KEYS)
        self.assertEqual(self.remote(*self.publish(), ok=False), "STOP fetch")

    def test_storage_access_before_switch(self):
        self.update_compose()
        self.failure("storage_denied", "STOP storage-access", 0)

    def test_group_keys_retry_after_failed_smoke(self):
        self.update_compose()
        self.failure("tests", "STOP smoke", 0)
        self.env["fault"] = ""
        self.assertIn("LIVE ", self.remote(*self.publish(stable=self.target)))
        self.assertEqual(self.git("-C", "origin", "tag"), "0.1.0")

    def test_group_keys_rollback(self):
        self.update_compose()
        self.failure("menu", "ROLLED_BACK health", 2)
        self.assertIn("first", (self.lab / "volume").read_text())
        self.assertEqual((self.lab / "mounted").read_text().strip(), "ucho_group-keys")
        self.assertIn("READY ", self.remote("check", self.target, self.target))
        self.assertNotIn("volume rm", (self.lab / "calls").read_text())

    def blocked(self, fault, reason):
        self.env["fault"] = fault
        output = self.remote(*self.publish(), ok=False)
        self.assertIn("ROLLBACK_BLOCKED health " + reason, output)
        self.assertIn(self.new, (self.lab / "live").read_text())
        self.assertEqual(self.new, (self.lab / "ucho-bot").read_text().strip())
        self.assertEqual((self.lab / "calls").read_text().count("up -d"), 1)
        self.assertEqual((self.lab / ("ucho-bot:rollback-" + self.old[7:])).read_text().strip(), self.old)

    def test_unmarked_version(self):
        self.blocked("unmarked", "version")

    def test_unmarked_candidate(self):
        self.failure("unmarked_new", "STOP backup-ready", 0)
        self.assertNotIn("stop ", (self.lab / "calls").read_text())

    def incompatible(self, previous, candidate):
        self.env.update(old_contract=previous, new_contract=candidate)
        if candidate == "3":
            self.blocked("menu", "version")
        else:
            self.failure("menu", "STOP backup-ready", 0)
            self.assertNotIn("stop ", (self.lab / "calls").read_text())
        self.assertNotIn("deploy.check_rollback", (self.lab / "calls").read_text())

    def test_legacy_reader(self):
        self.incompatible("1", "3")

    def test_legacy_candidate(self):
        self.incompatible("2", "1")

    def test_equal_unknown_versions(self):
        self.incompatible("4", "4")

    def test_fallback_and_redeploy(self):
        self.update_compose()
        self.env["fault"] = "reserve"
        failed = self.remote(*self.publish(), ok=False)
        self.assertIn("ROLLED_BACK health " + self.env["reserve"], failed)
        self.assertNotIn("LIVE ", failed)
        self.assertIn(self.env["reserve"], (self.lab / "live").read_text())
        self.assertIn("update --restart=no", (self.lab / "calls").read_text())
        self.env.update(fault="", old=self.env["reserve"], old_contract="3")
        self.assertIn("LIVE ", self.remote(*self.publish(stable=self.target)))

    def test_reserve_failed(self):
        self.env["fault"] = "reserve_failed"
        self.assertIn("ROLLBACK_FAILED health", self.remote(*self.publish(), ok=False))
        self.assertNotIn("update --restart=unless-stopped", (self.lab / "calls").read_text())

    def test_no_reserve(self):
        self.failure("no_reserve", "STOP backup-ready", 0)
        self.assertNotIn("stop ", (self.lab / "calls").read_text())

    def test_wrong_reserve_source(self):
        self.failure("wrong_overlay", "STOP backup-ready", 0)

    def test_reader_rejects_candidate_choice(self):
        self.blocked("reserve_declined", "state")

    def test_reserve_receipt_bound_to_id(self):
        args = self.publish()
        pin = self.lab / "cutover-control" / (self.target + ".reserve")
        pin.write_text(self.target + " " + self.new + "\n")
        self.assertIn("STOP backup-ready", self.remote(*args, ok=False))
        self.assertNotIn("stop ", (self.lab / "calls").read_text())

    def test_wrong_previous_image(self):
        self.blocked("wrong_old", "version")

    def test_wrong_uid(self):
        self.env["fault"] = "other_uid"
        self.assertEqual(self.remote("check", self.target, self.before, ok=False), "STOP compose")

    def test_standard_uid(self):
        self.env["account"] = "10001:10001"
        self.update_compose()
        self.failure("menu", "ROLLED_BACK health", 2)

    def test_return_to_previous_reader_v3(self):
        self.env["old_contract"] = "3"
        self.failure("menu", "ROLLED_BACK health", 2)

    def test_equal_obsolete_versions(self):
        self.incompatible("1", "1")

    def test_read_failed(self):
        self.blocked("unreadable", "state")

    def test_new_pending_during_check(self):
        self.blocked("pending", "state")

    def test_stop_failed(self):
        self.blocked("stop_failed", "stop")

    def test_wrong_new_mount_blocks_rollback(self):
        self.update_compose()
        self.blocked("wrong_mount", "mounts")

    def test_failure_after_volume_creation_keeps_original(self):
        self.update_compose()
        self.failure("before_recreate", "ROLLED_BACK switch", 1)
        self.assertFalse((self.lab / "mounted").exists())
        self.assertIn("first", (self.lab / "volume").read_text())

    def test_missing_keys_volume(self):
        self.update_compose()
        self.assertIn("LIVE ", self.remote(*self.publish()))
        (self.lab / "volume").unlink()
        self.assertEqual(self.remote("check", self.target, self.target, ok=False), "STOP compose")

    def test_keys_denied_on_first_start_rolls_back(self):
        self.update_compose()
        self.failure("keys_denied", "ROLLED_BACK keys-access", 2)
        self.assertIn("first", (self.lab / "volume").read_text())

    def test_keys_denied_on_running_bot_blocks_release(self):
        self.update_compose()
        self.assertIn("LIVE ", self.remote(*self.publish()))
        self.env["fault"] = "keys_denied"
        self.assertEqual(self.remote("check", self.target, self.target, ok=False), "STOP keys-access")
        self.assertEqual((self.lab / "calls").read_text().count("up -d"), 1)

    def test_dockerignore_still_protected(self):
        (self.lab / "source/.dockerignore").write_text("changed")
        self.update_compose()
        self.assertEqual(self.remote(*self.publish(), ok=False), "STOP fetch")
        self.assertNotIn("image tag", (self.lab / "calls").read_text())

    def test_unapproved_compose_change(self):
        self.update_compose(COMPOSE.replace("/group-keys", "/wrong"))
        self.assertEqual(self.remote(*self.publish(), ok=False), "STOP fetch")
        self.assertEqual(self.git("-C", "app", "rev-parse", "HEAD"), self.before)

    def test_cannot_remove_group_keys(self):
        self.update_compose()
        self.assertIn("LIVE ", self.remote(*self.publish()))
        self.before = self.target
        self.update_compose(LEGACY)
        self.assertEqual(self.remote(*self.publish(), ok=False), "STOP fetch")

    def test_foreign_or_redirected_volume(self):
        self.update_compose()
        for meta in ("local local plain other group-keys first",
                     "local local custom ucho group-keys first"):
            (self.lab / "volume").write_text(meta)
            self.assertEqual(self.remote("check", self.target, self.before, ok=False), "STOP compose")

    def test_replaced_volume(self):
        (self.lab / "volume").write_text("local local plain ucho group-keys first")
        self.update_compose()
        self.failure("replace", "STOP before-switch", 0)

    def test_extra_mount(self):
        self.env["fault"] = "extra"
        self.assertEqual(self.remote("check", self.target, self.before, ok=False), "STOP compose")

    def test_changed_override(self):
        self.update_compose()
        self.failure("override", "STOP before-switch", 0)

    def test_unexpected_config_hash(self):
        self.failure("drift", "ROLLED_BACK health", 2)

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
        self.assertNotIn("deploy.patch_notes", (self.lab / "calls").read_text())
        self.assertEqual(self.git("-C", "origin", "rev-parse", "stable"), self.target)


if __name__ == "__main__":
    unittest.main()

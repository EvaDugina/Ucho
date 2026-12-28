#requires -Version 7.4
# Обе основы собираются из Git без переключения ветки и доступа к локальным данным.
param([string]$Revision = 'HEAD', [string]$PythonImage = 'python:3.12-slim-bookworm')
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$tree = git rev-parse --verify --end-of-options "$Revision^{tree}"
$old = 'bd463ce7d9f1ee2029c2091511052f61f1b5e793'
$base = 'ae89d93ab4335a9084511da14146b69d217af233'
if ((git rev-parse --verify '0.3.0^{commit}') -ne $old) { throw 'Изменилась основа 0.3.0' }
foreach ($sha in $old,$base) {
    git archive --format=tar $sha -- Dockerfile .dockerignore bot tests deploy prompts pytest.ini ruff.toml requirements*.txt |
        docker build --build-arg "UCHO_VERSION=$sha" --build-arg "PYTHON_BASE_IMAGE=$PythonImage" -t "ucho-base:$sha" -
}
git archive --format=tar $tree -- deploy/Reserve.Dockerfile bot/main.py bot/owner/dashboard.py bot/owner/service.py `
    bot/repositories/request_state.py bot/services/private_delivery.py deploy/check_rollback.py deploy/check_storage.py `
    tests/test_rollback_guard.py tests/test_reserve.py |
    docker build -f deploy/Reserve.Dockerfile --build-arg "BASE=ucho-base:$base" --build-arg "SAFE_TREE=$tree" -t "ucho-reserve:$tree" -
$reader = docker image inspect --format '{{.Id}}' "ucho-reserve:$tree"
docker run --rm --network none --read-only --tmpfs /tmp:rw,size=256m,mode=1777 $reader `
    pytest -p no:cacheprovider --tb=short tests/smoke tests/test_reserve.py tests/test_rollback_guard.py tests/test_mvp_receipts.py `
    tests/test_admin_expansion.py tests/test_lisa_thought.py tests/test_mvp_revocation.py tests/test_owner.py tests/test_delegates.py
Write-Output "RESERVE VERIFIED $tree $reader"

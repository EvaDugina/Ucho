#requires -Version 7.4
param(
    [string] $Revision = 'HEAD',
    [string] $PythonImage = 'python:3.12-slim-bookworm',
    [string] $ReleaseImage = 'python:3.12-bookworm'
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
Push-Location (Join-Path $PSScriptRoot '..')
try {
    # Одинаковое дерево для образа и проверок Bash/Git. Локальный .env не участвует.
    $tree = git rev-parse --verify --end-of-options "$Revision^{tree}"
    $image = "ucho-check:$tree"
    git archive --format=tar $tree -- Dockerfile .dockerignore bot tests deploy prompts pytest.ini ruff.toml requirements*.txt |
        docker build --build-arg "UCHO_VERSION=$tree" --build-arg "PYTHON_BASE_IMAGE=$PythonImage" -t $image -
    $id = docker image inspect --format '{{.Id}}' $image
    docker run --rm --network none --tmpfs /tmp:rw,size=256m,mode=1777 -e VAULT_PATH=/tmp/ucho-test -e BACKUP_PATH=/tmp/test-backups $id sh -ec '
        python -m deploy.check_storage
        python -m deploy.check_lock
        pip check
        python -m bot.services.apples
        ruff check --no-cache bot tests deploy
        pytest -p no:cacheprovider --tb=short tests/smoke
        pytest -p no:cacheprovider --tb=short --ignore=tests/smoke tests
    '
    git archive --format=tar $tree -- .agents/skills/server-deploy docker-compose.yml deploy/lib.sh |
        docker run --rm --network none -i $ReleaseImage sh -ec '
            cd /tmp
            tar -xf -
            python -m unittest discover -s .agents/skills/server-deploy/tests
        '
    Write-Output "VERIFIED $tree $id"
} finally {
    Pop-Location
}

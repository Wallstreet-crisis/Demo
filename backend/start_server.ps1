$ErrorActionPreference = "Stop"

# LLM 提供方：DeepSeek。API Key 优先从环境变量读取（不落盘到仓库）。
# 若未设置且希望使用已持久化在 DB 的加密配置，可留空。
if (-not $env:DEEPSEEK_API_KEY) {
    $env:DEEPSEEK_API_KEY = ""
}
$env:OPENROUTER_PROVIDER = "deepseek"
$env:OPENROUTER_MODEL = "deepseek-v4-flash"
$env:OPENROUTER_BASE_URL = "https://api.deepseek.com/v1"
$env:OPENROUTER_TIMEOUT_SECONDS = "30"

$env:PYTHONPATH = Join-Path $PSScriptRoot "src"
$env:IF_HOSTING_LLM_COOLDOWN_SECONDS = "10"
$env:IF_HOSTING_MAX_SKILLS_PER_TICK = "5"
$env:IF_SCHEDULER_VERBOSE = "1"

Set-Location $PSScriptRoot
$logFile = Join-Path $PSScriptRoot "server_output.log"
python -c "import uvicorn; uvicorn.run('ifrontier.app.main:create_app', host='0.0.0.0', port=8010, factory=True, reload=False)" *>&1 | Out-File -FilePath $logFile -Encoding utf8

# OpenCode CLI и Desktop

OpenCode использует пользовательского провайдера, совместимого с OpenAI API.
Правила ключей и общие проверки: [README.md](README.md).

## Настройка

Добавьте провайдера в конфигурацию OpenCode. В существующем файле сохраните остальные провайдеры.

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "ru-llm-proxy/glm-5.3-flash",
  "provider": {
    "ru-llm-proxy": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "ru-llm-proxy",
      "options": {
        "baseURL": "http://localhost:4000/v1",
        "apiKey": "{env:RU_LLM_PROXY_TOKEN}"
      },
      "models": {
        "glm-5.3-flash": {"name": "GLM-5.3-Flash"},
        "glm-5.3": {"name": "GLM-5.3"}
      }
    }
  }
}
```

Клиент получает только пользовательский ключ LiteLLM. Ключи провайдеров и
`LITELLM_MASTER_KEY` остаются на сервере.

## Проверка

Выберите `ru-llm-proxy/glm-5.3-flash` и выполните [тест подключения](README.md#проверка-подключения).
Администратор отдельно проверяет маршрут `POST /v1/chat/completions` на сервере:

```bash
make client-auth-smoke STACK=litellm-presidio
```

## Ссылки

- [Провайдеры OpenCode](https://opencode.ai/docs/providers/)
- [Пользовательские ключи LiteLLM](https://docs.litellm.ai/docs/proxy/virtual_keys)

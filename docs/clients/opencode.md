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

Для [закрепления диалога](../routing.md#привязка-к-диалогу) GLM и NOLIM
подходит стабильный `X-Session-Id`, `X-Session-Affinity` или
`X-OpenCode-Session`. Не прописывайте один ID в общих настройках:
каждому диалогу и субагенту нужен свой. Без ID действует балансировка.

Для NOLIM выберите доступное вашему ключу имя из `GET /v1/models`.
В проверенном режиме Chat Completions OpenCode передаёт историю сам.
Для одного диалога после перезапуска используйте его возобновление,
а не новый сеанс с тем же текстом. Закрепление за ключом не гарантирует
попадания в кэш модели.

## Проверка

Выберите `ru-llm-proxy/glm-5.3-flash` и выполните [тест подключения](README.md#проверка-подключения).
Администратор отдельно проверяет маршрут `POST /v1/chat/completions` на сервере:

```bash
make client-auth-smoke STACK=litellm-presidio
```

## Ссылки

- [Провайдеры OpenCode](https://opencode.ai/docs/providers/)
- [Пользовательские ключи LiteLLM](https://docs.litellm.ai/docs/proxy/virtual_keys)

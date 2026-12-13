"""Model bindings available to all trusted Core plugins."""
from copy import deepcopy
from types import SimpleNamespace


class ModelUnavailable(Exception):
    pass


class Provider:
    def __init__(self, spec, source, api_key):
        self.provider_config = spec
        self._source = source
        self._api_key = api_key

    def meta(self):
        return SimpleNamespace(id=self.provider_config["id"])

    def get_model(self):
        return self.provider_config["model"]

    async def text_chat(self, *, prompt, system_prompt, image_urls=None, **unused):
        async with self._new_client() as client:
            return await self._chat(client, prompt, system_prompt, image_urls)

    def _new_client(self, timeout=None):
        import httpx
        from openai import AsyncOpenAI
        source = self._source
        transport = httpx.AsyncClient(proxy=source.get("proxy") or None, trust_env=False)
        return AsyncOpenAI(api_key=self._api_key, base_url=source.get("api_base") or None,
                           http_client=transport, default_headers=source.get("custom_headers") or {},
                           max_retries=0, timeout=timeout or float(source.get("timeout") or 120))

    async def responses_create(self, *, timeout=None, **options):
        async with self._new_client(timeout) as client:
            return await client.responses.create(model=self.get_model(), **options)

    async def chat_completions_create(self, *, timeout=None, **options):
        async with self._new_client(timeout) as client:
            return await client.chat.completions.create(model=self.get_model(), **options)

    async def _chat(self, client, prompt, system_prompt, image_urls):
        spec = self.provider_config
        extras = dict(spec.get("custom_extra_body") or {})
        if spec["type"] == "openai_responses":
            content = [{"type": "input_text", "text": prompt}]
            content.extend({"type": "input_image", "image_url": u} for u in image_urls or ())
            response = await client.responses.create(
                model=self.get_model(), instructions=system_prompt, store=False,
                input=[{"role": "user", "content": content}], extra_body=extras)
            return SimpleNamespace(completion_text=response.output_text, raw_completion=response)
        content = [{"type": "text", "text": prompt}]
        content.extend({"type": "image_url", "image_url": {"url": u}} for u in image_urls or ())
        response = await client.chat.completions.create(
            model=self.get_model(), messages=[{"role": "system", "content": system_prompt},
                                             {"role": "user", "content": content}], extra_body=extras)
        message = response.choices[0].message
        return SimpleNamespace(completion_text=message.content, tools_call_name=message.tool_calls,
                               raw_completion=response)


class ModelBindings:
    def __init__(self, catalog):
        self._catalog = catalog

    def get_all_providers(self):
        document = self._catalog.snapshot()
        keys = {name: self._catalog.resolve_key(source) for name, source in document["sources"].items()}
        return [self._wrap(spec, document, keys[spec["source"]]) for spec in document["models"]
                if spec.get("enabled", True) and keys[spec["source"]]]

    @staticmethod
    def _wrap(spec, document, api_key):
        source = document["sources"][spec["source"]]
        return Provider({**deepcopy(spec), "type": source["type"], "api_base": source.get("api_base")}, source, api_key)

    def get(self, binding_id):
        document = self._catalog.snapshot()
        for spec in document["models"]:
            if spec["id"] == binding_id and spec.get("enabled", True):
                key = self._catalog.resolve_key(document["sources"][spec["source"]])
                if key:
                    return self._wrap(spec, document, key)
                break
        raise ModelUnavailable("模型绑定未配置或缺少密钥")

    async def get_current_chat_provider_id(self, umo=None):
        return self._catalog.snapshot().get("default", "")

    async def llm_generate(self, *, chat_provider_id, **kwargs):
        return await self.get(chat_provider_id).text_chat(**kwargs)

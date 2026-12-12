import os
import requests
from dotenv import load_dotenv

load_dotenv()

AI_PROVIDER = os.getenv("AI_PROVIDER", "local").lower()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")


class OllamaService:
    def __init__(self):
        self.provider = AI_PROVIDER

        # Local Ollama config
        self.model = os.getenv("LOCAL_LLM_MODEL", "llama3:latest")
        self.endpoint = os.getenv("LOCAL_LLM_ENDPOINT", "http://127.0.0.1:11434/api/generate")
        self.timeout_seconds = int(os.getenv("OLLAMA_TIMEOUT_SECONDS", "120"))
        self.base_url = self.endpoint.split("/api/")[0]
        self.tags_endpoint = f"{self.base_url}/api/tags"

        # Cloud (Groq) config
        self.groq_api_key = GROQ_API_KEY
        self.groq_model = GROQ_MODEL
        self.groq_endpoint = "https://api.groq.com/openai/v1/chat/completions"

    def health(self) -> dict:
        if self.provider == "groq":
            if not self.groq_api_key:
                return {"ok": False, "error": "GROQ_API_KEY is missing in environment variables."}
            return {"ok": True, "model": self.groq_model, "provider": "groq"}

        try:
            response = requests.get(self.tags_endpoint, timeout=10)
            response.raise_for_status()
            data = response.json()
        except requests.exceptions.ConnectionError:
            return {
                "ok": False,
                "error": "Unable to connect to Ollama. Make sure Ollama is running at http://127.0.0.1:11434.",
            }
        except requests.exceptions.Timeout:
            return {"ok": False, "error": "Ollama health check timed out. Make sure Ollama is running and responsive."}
        except requests.exceptions.RequestException as exc:
            return {"ok": False, "error": f"Ollama health check failed: {str(exc)}"}
        except ValueError:
            return {"ok": False, "error": "Ollama returned an invalid health-check response."}

        models = [model.get("name", "") for model in data.get("models", [])]
        if self.model not in models:
            return {
                "ok": False,
                "error": f"Ollama model '{self.model}' is unavailable. Install it with: ollama pull {self.model}",
                "available_models": models,
            }
        return {
            "ok": True,
            "model": self.model,
            "endpoint": self.endpoint,
            "available_models": models,
        }

    def generate(self, prompt: str) -> str:
        if self.provider == "groq":
            return self._generate_groq(prompt)

        try:
            response = requests.post(
                self.endpoint,
                json={"model": self.model, "prompt": prompt, "stream": False},
                timeout=self.timeout_seconds,
            )
            if response.status_code == 404:
                raise RuntimeError(f"Ollama model '{self.model}' is unavailable. Install it with: ollama pull {self.model}")
            response.raise_for_status()
            data = response.json()
        except requests.exceptions.ConnectionError as exc:
            raise RuntimeError("Unable to connect to Ollama. Make sure Ollama is running at http://127.0.0.1:11434.") from exc
        except requests.exceptions.Timeout as exc:
            raise RuntimeError("Ollama request timed out while generating SQL.") from exc
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(f"Ollama request failed: {str(exc)}") from exc
        except ValueError as exc:
            raise RuntimeError("Ollama returned invalid JSON.") from exc

        generated = data.get("response")
        if not isinstance(generated, str) or not generated.strip():
            raise RuntimeError("Ollama returned an invalid response without generated SQL text.")
        return generated

    def _generate_groq(self, prompt: str) -> str:
        if not self.groq_api_key:
            raise RuntimeError("GROQ_API_KEY is not set in Render environment variables.")

        try:
            response = requests.post(
                self.groq_endpoint,
                headers={
                    "Authorization": f"Bearer {self.groq_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self.groq_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.1,
                },
                timeout=self.timeout_seconds,
            )
            if not response.ok:
                raise RuntimeError(f"Groq API error ({response.status_code}): {response.text}")
            response.raise_for_status()
            data = response.json()
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise RuntimeError("Groq API returned an empty response.")
            return content
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(f"Groq API request failed: {str(exc)}") from exc
        except (KeyError, IndexError, ValueError) as exc:
            raise RuntimeError("Groq API returned an unexpected response format.") from exc

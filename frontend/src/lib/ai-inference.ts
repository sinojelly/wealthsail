const providerNames: Record<string, string> = {
  codex: "Codex CLI",
  openai: "OpenAI",
  deepseek: "DeepSeek",
};

export function aiProviderLabel(providerCode: string) {
  return providerNames[providerCode] ?? providerCode;
}

import { IframeStamper, KeyFormat } from "@turnkey/iframe-stamper";
import { useRouter } from "next/router";
import { useEffect, useRef, useState } from "react";

type RuntimeConfig = { organizationId: string; userId: string; iframeUrl: string };

export default function Home() {
  const router = useRouter();
  const stamper = useRef<IframeStamper | null>(null);
  const [config, setConfig] = useState<RuntimeConfig | null>(null);
  const [stage, setStage] = useState("loading");
  const [error, setError] = useState("");
  const token = typeof router.query.token === "string" ? router.query.token : "";

  async function request(path: string, body = {}) {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify(body), cache: "no-store"
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "request failed");
    return data;
  }

  useEffect(() => {
    if (!router.isReady || !token) return;
    request("/api/config").then((value) => {
      setConfig(value);
      const next = new IframeStamper({
        iframeUrl: value.iframeUrl,
        iframeContainer: document.getElementById("turnkey-import")!,
        iframeElementId: "turnkey-import-frame"
      });
      return next.init().then(() => {
        stamper.current = next;
        setStage("ready");
      });
    }).catch((e) => { setError(e.message); setStage("error"); });
    return () => { stamper.current?.clear(); stamper.current = null; };
  }, [router.isReady, token]);

  async function establish() {
    if (!stamper.current || !config) return;
    setStage("working"); setError("");
    try {
      const data = await request("/api/init");
      const ok = await stamper.current.injectImportBundle(
        data.importBundle, config.organizationId, config.userId);
      if (!ok) throw new Error("Turnkey iframe rejected secure channel");
      setStage("input");
    } catch (e) { setError(e instanceof Error ? e.message : "failed"); setStage("ready"); }
  }

  async function importKey() {
    if (!stamper.current) return;
    setStage("working"); setError("");
    try {
      const encryptedBundle = await stamper.current.extractKeyEncryptedBundle(
        KeyFormat.Hexadecimal);
      const result = await request("/api/import", { encryptedBundle });
      setStage("success");
      sessionStorage.setItem("turnkeyPrivateKeyId", result.privateKeyId);
    } catch (e) { setError(e instanceof Error ? e.message : "failed"); setStage("input"); }
  }

  return <main>
    <section>
      <h1>Owner signer import</h1>
      <p className="warning">Только для owner-пилота. Вводи ключ лишь в поле Turnkey ниже.</p>
      <p>Страница доступна через SSH-туннель. Приложение получает только зашифрованный bundle.</p>
      {!token && <p className="error">В ссылке отсутствует одноразовый токен.</p>}
      <div id="turnkey-import" className={stage === "input" ? "iframe shown" : "iframe"} />
      {stage === "ready" && <button onClick={establish}>Создать защищённый канал</button>}
      {stage === "input" && <button onClick={importKey}>Зашифровать и импортировать</button>}
      {(stage === "loading" || stage === "working") && <p>Подготовка…</p>}
      {stage === "success" && <p className="success">Импорт подтверждён, адрес совпал с owner EOA. Закрой эту страницу.</p>}
      {error && <p className="error">{error}</p>}
    </section>
  </main>;
}

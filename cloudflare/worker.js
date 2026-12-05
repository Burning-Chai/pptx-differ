// pptx-differ.yanou.uk → Cloud Run (*.run.app) の中継.
// - Cloud Run は Host ヘッダで振り分けるため、転送先の URL のホストに差し替える
//   （無料プランでは Origin Rules の Host 書き換えが使えないため Worker で行う）
// - 秘密ヘッダを付け、run.app への直接アクセスと区別できるようにする
// - 本文はストリーミングで素通しにし、中身には触れない
// 転送先が Cloudflare の外なので、CF-Connecting-IP には利用者の IP がそのまま入る.
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const origin = new URL(env.ORIGIN_URL);
    url.protocol = origin.protocol;
    url.host = origin.host;

    const headers = new Headers(request.headers);
    headers.set("x-origin-secret", env.ORIGIN_SECRET);

    return fetch(url, {
      method: request.method,
      headers,
      body: request.body,
      redirect: "manual", // アプリのリダイレクト（/verify など）はそのままブラウザへ返す
    });
  },
};

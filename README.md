# PPTX Diff

2つの PowerPoint ファイル（.pptx）を比べて、テキスト・フォント・見た目の違いを HTML レポートにするツールです。

- **公開サービス**：https://pptx-differ.yanou.uk （個人運営・無料・利用量の上限あり）
- **自分の環境で動かす**：下の「セルフホスト」を参照

## できること

- スライドの追加・削除・移動を、内容の類似度で自動的に対応付け
- テキストの変更を文字単位で表示（削除は赤の打ち消し線、追加は緑）
- フォント（名前・サイズ・太字・斜体・色）の変更、表のセル、グラフの値、スピーカーノートの変更
- 図形や画像の追加・削除・差し替え・移動
- スライドを画像にして見た目を比較し、変更箇所を赤枠で表示。旧↔新のブリンク比較

## データの扱い

- アップロードされたファイルは比較のためだけに使い、処理が終わるとすぐに削除します。**保存はしません**
- 保存するのは、費用の上限を管理するための送信量の合計値（バイト数）だけです
- ファイルを扱うページでは、Content-Security-Policy で**外部スクリプトを一切禁止**しています。広告や解析ツールは入っていません

詳しくは公開サービスの「このサービスについて」ページを参照してください。

## セルフホスト

Docker があれば、手元で同じものを動かせます。ファイルは自分の環境から一切外に出ません。

```bash
git clone https://github.com/Burning-Chai/pptx-differ.git
cd pptx-differ
cp .env.example .env
docker compose up
```

ブラウザで http://localhost:19481 を開いてください。

CLI から使う場合：

```bash
curl -X POST http://localhost:19481/diff \
  -F "old_file=@old.pptx" -F "new_file=@new.pptx" -o report.html
```

`.env` の公開運用向けの変数（Turnstile、利用量の上限など）は、空のままで無効になります。

## 開発について

このプロジェクトは個人がメンテナンスしています。**プルリクエストは受け付けていません**。不具合の報告や要望は Issue へお願いします。fork は自由です（ライセンスの条件に従ってください）。

## 応援

役に立ったら [GitHub Sponsors](https://github.com/sponsors/Burning-Chai) で応援してもらえるとうれしいです。いただいた支援は、公開サービスの利用量の上限を引き上げる費用に充てます。

## ライセンス

[GNU Affero General Public License v3.0](https://www.gnu.org/licenses/agpl-3.0.html)（AGPL-3.0）

改造したものを公開サービスとして提供する場合は、利用者にそのソースコードを公開する必要があります。

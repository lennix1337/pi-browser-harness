# Referência do Pi Browser Harness

Controle nativo de navegador no Pi, usando [browser-use/browser-harness](https://github.com/browser-use/browser-harness), na versão fixada em `pyproject.toml`. Ferramenta `browser_harness` e skill `pi-browser-harness`, no formato do browser-use 1.0: sete ações (`status`, `open`, `exec`, `state`, `screenshot`, `close`, `read`). `exec` roda uma célula Python numa aba própria, com variáveis que persistem por aba e o estado acessível compacto (`[id] papel "nome"`) impresso depois de cada passo que age. `state` e `screenshot` (JPEG, lado maior 1280) só leem. O Chrome não desenha uma aba que não é a da frente da janela: durante a captura um screencast mínimo mantém o desenho, sem mostrar a aba a ninguém. Se mesmo assim não vier imagem em 4 s, a aba é trazida para a frente e a captura é pedida de novo, uma vez; no navegador de outro PC, nunca.

## Instalação

```sh
git clone https://github.com/lennix1337/pi-browser-harness.git
cd pi-browser-harness
npm ci --ignore-scripts
npm run setup
npm run hooks:install
```

Pelo npm, sem clonar: `pi install npm:@lennix1337/pi-browser-harness` e depois `npm run setup` dentro da pasta em que o Pi instalou o pacote, que cria o `.venv` do Python.

Requer Node 24.2+, `uv` e Edge/Chrome instalado. `uv sync --frozen --python 3.12` usa ambiente `.venv` local e dependências fixadas por `uv.lock`; não instala ferramentas globais. Depois de um `git pull` que muda a versão, rode `npm run setup` de novo: até lá, `status` e `open` avisam em `outdated`. `npm run hooks:install` configura `git config core.hooksPath .githooks` para executar o lint de comentários e a checagem de tipos TypeScript (`.githooks/pre-commit`) antes de cada commit, mantendo a instalação compatível com `npm ci --ignore-scripts`. Adicione o caminho absoluto deste pacote a `packages` em `~/.pi/agent/settings.json` e faça `/reload` uma vez. Os dotfiles do proprietário já contêm pacote, pin e instaladores Windows/macOS.

```sh
npm run browser -- start            # perfil isolado, janela visível
npm run browser -- start --headless # teste descartável
npm run browser -- status           # verifica o navegador registrado via /json/version
npm run browser -- stop             # somente a instância própria identificada
```

O launcher imprime um endpoint de porta dinâmica, que a ferramenta usa por padrão. No Linux não é preciso rodar o `start`: `open` sem `endpoint` (e sem `PI_BROWSER_HARNESS_CDP_URL`) liga esse navegador quando nenhum responde, e as sessões que abrem ao mesmo tempo esperam a mesma partida. Esse navegador recebe só as variáveis de ambiente que o Chromium usa, sem os tokens do processo do Pi. No Windows e no macOS, onde ele abriria uma janela na tela, rode o `start` antes. Para outro navegador, passe o endpoint em `browser_harness({action:"open",endpoint:"http://127.0.0.1:PORT",url:"https://example.com"})`. `status` da ferramenta não inicia conexão/navegador. `PI_BROWSER_HARNESS_CDP_URL` pode configurar o endpoint padrão; não confunda a porta com comprovação do perfil. `PI_BROWSER_HARNESS_EXECUTABLE` seleciona um executável instalado (também o [Blood](https://github.com/context-dot-dev/blood-browser), um navegador leve sem janela: o launcher o reconhece pelo nome `blood-browser`; use uma pasta de perfil só dele, e outro `endpoint` com Chrome para login, 3D, áudio, vídeo, captura final de tela e sites que barram robôs; no Blood 0.1.12, a captura de um elemento dentro de uma área reduzida e rolável sai deslocada e o que a página guarda na janela logo após `window.open()` se perde quando o pop-up carrega); no modo `--headless`, salvo com o Blood, o launcher prefere o `chrome-headless-shell` (`PI_BROWSER_HARNESS_HEADLESS_EXECUTABLE`, ou o mais novo instalado com `npx @puppeteer/browsers install chrome-headless-shell@stable --path ~/.cache/headless-shell`), que não deixa janelas fantasmas no Alt+Tab do Windows; `PI_BROWSER_HARNESS_HOME` muda a pasta de estado/capturas (padrão: `~/.cache/pi-browser-harness`).

### Navegador de outro PC

`browser_harness({action:"open",host:"NOME",url:"https://example.com"})` abre a aba no navegador já aberto em outra máquina, pelo nome dela no `ssh`. A ferramenta abre um túnel `ssh` até a porta 9222 do loopback de lá, ou usa o que já existe, e o refaz se ele cair: a aba, a página e as variáveis continuam. Um túnel serve a todas as sessões e fica aberto até o PC sair da rede. Precisa de `ssh` sem senha a partir de um Linux ou macOS, e do navegador de lá iniciado com `--remote-debugging-port=9222`. PC desligado e navegador sem controle têm erros diferentes, cada um com o que fazer.

A resposta traz `profile`, a pasta do perfil onde a aba nasceu (o CDP não deixa escolher: é o da última janela usada lá, e só `chrome://version` diz qual): confira a conta antes de agir. Lá a ferramenta nunca traz uma aba para a frente nem põe em repouso a que está à vista, e `upload` é recusado, porque o arquivo teria de estar no disco de lá.

`PI_BROWSER_HARNESS_PROFILE=<pasta>` usa sempre o mesmo perfil, e os logins ficam entre um `start` e outro (o padrão é um perfil novo por `start`). Se já há um navegador vivo nesse perfil sem registro em `browser.json`, o `start` o registra de novo e devolve `running`: o Chromium não abre o mesmo perfil duas vezes (sai com o código 21). `PI_BROWSER_HARNESS_PROXY` (por exemplo `socks5://127.0.0.1:1080`) manda todo o tráfego do navegador por esse proxy, útil para sair pelo IP de outra máquina via `ssh -D`. O navegador não se anuncia como automatizado (`navigator.webdriver=false`), porque o login do Google e o Cloudflare recusam quem se anuncia; no modo `--headless` (e num servidor sem tela) o launcher troca o user agent `HeadlessChrome` pelo do Chrome normal da mesma versão principal; se a versão não for detectada, o user agent fica como está.

Se o navegador que o `start` abriu não fica pronto (porta de depuração em 45 s, identidade do perfil), o `start` encerra esse processo e os filhos dele antes de falhar, e o erro diz que ele foi fechado: basta rodar `start` de novo. Quando o encerramento não pôde ser confirmado, o erro diz isso e traz o pid. O perfil criado fica, com o `browser.log`.

O navegador isolado fecha sozinho depois de 30 minutos sem nenhuma ação de página (`open`, `exec`, `state`...; `status` e `read` não contam). A extensão confere a cada minuto, fecha só a instância registrada em `browser.json` cuja identidade confere, com o mesmo fechamento verificado do `stop`, e mantém o perfil. `PI_BROWSER_HARNESS_IDLE_MINUTES` muda o prazo; `0` desliga.

`PI_BROWSER_HARNESS_ONLY_ROOT=<raiz do pacote>` (para benchmarks que carregam duas cópias do pacote com `pi -e`): só a cópia cuja raiz resolve para esse caminho registra `browser_harness`; qualquer outra não registra nada (nem ferramenta, nem timer ocioso). Vazio ou ausente mantém o comportamento normal. `status` informa `root` e, em um checkout, `head`.

## Padrão de uso

Leia [a skill](../skills/pi-browser-harness/SKILL.md) para o fluxo e as regras. Use **Code Mode** para agrupar I/O independente ou combinar aquisição e cálculo já conhecido; use **REPL** para cálculo puro com estado entre etapas dependentes; use **Browser Harness** quando precisa interagir com o navegador ou renderização JS. Pesquisa/leitura pública simples continua nas ferramentas web.

A primeira operação cria aba própria em segundo plano e retorna seu ID. Para isolar cookies e storage (por exemplo, fluxo deslogado ou vários usuários no mesmo navegador), passe `isolatedContext: "nome"` em `open`: abas com o mesmo nome compartilham estado, nomes diferentes ficam isolados, e ao fechar a última aba do contexto ele é descartado no Chromium (`"default"` ou omitido usa o contexto padrão; no encerramento da sessão, abas deixadas abertas em repouso mantêm seu contexto para inspeção). As operações seguintes usam ID + sessão CDP explícita, nunca a aba ativa. A aba nasce em segundo plano, mas com emulação de foco: sem isso o Chromium roda timers encadeados a cerca de um por segundo (medido: 12 `setTimeout` de 10 ms levavam ~11 s; com a emulação, ~0,2 s). Uma aba sem ação há 10 minutos, ou cuja sessão Pi terminou, para: não desenha, não roda timers nem vídeo, e não gasta processador. A página, os campos preenchidos e o login ficam; a próxima ação (ou alguém selecionar a aba) a acorda, com a mídia em pausa. No Windows, no macOS e no navegador de outro PC, a aba da frente da janela não para, porque alguém pode estar lendo; no Linux (servidor com tela virtual) ela também para. Uma aba sem ação há 24 horas é fechada, mesmo que a sessão que a abriu já tenha terminado: cada aba aberta tem um arquivo em `tabs/` na pasta de estado, e só abas com esse registro são fechadas. No navegador de outro PC, uma aba que já está em outro endereço fica: alguém seguiu com ela. Toda resposta começa com uma linha JSON `{"status","tab","url"}`; `status` é `ok`, `error` (nada foi despachado) ou `outcome_uncertain` (um efeito pode ter ocorrido: leia `state`, não repita). A saída passa de 12.000 caracteres? Fica inteira atrás de um recibo (`read`, 8 resultados, até 1 MiB cada).

Auxiliares da célula: `goto`, `state`, `click(id)`, `type(id, texto)`, `press`, `scroll(dy=0, dx=0, id=, selector=, x=, y=)` (rola a janela reportando o deslocamento real, traz elementos à vista inclusive em iframes via `DOM.scrollIntoViewIfNeeded`, ou envia roda do mouse nativa sobre contêiner/coordenadas reportando deslocamento real ou limite; `(x, y)` exige `dy` ou `dx` diferente de zero), `upload`, `js(expr)`, `webmcp_tools()`, `webmcp_call(name, args)`, `wait_for`, `wait_for_network_idle`, `network(trecho da URL)`, `network_detail(request_id)`, `network_body(request_id)`, `websockets(urlContains=, state=)`, `websocket_frames(request_id, direction=, limit=, since=, max_payload=, include_handshake=, redact_sensitive=)`, `sse_events(request_id=, urlContains=, event_name=, limit=, since=, max_data=, include_meta=)`, `intercept`/`intercept_status`/`intercept_stop`, `dialog(accept)`, `resize()`, `emulate()`, `screenshot` (página ou um elemento por `id`/`selector`, JPEG/PNG/WebP; a imagem de um elemento é o que a tela mostra no retângulo dele, limitada à área visível; com `omit_background` o padrão é PNG), `pdf` e `cdp(método, **params)`. `state()` sozinho imprime a página; guardado ou passado adiante (`s = state()`), só devolve o texto. `click` num checkbox ou radio escondido pelo estilo clica no que o representa na tela (o rótulo dele). Quando a página expõe ferramentas WebMCP (`navigator.modelContext`, via `registerTool` ou `provideContext`), `state()` inclui uma linha curta `webmcp: ferramenta1, ferramenta2` — prefira `webmcp_tools()` e `webmcp_call(name, args)` em vez de clicar/capturar tela. Um shim leve é instalado no início do documento apenas quando `navigator.modelContext` não existe no navegador (nunca sobrescreve uma implementação nativa). `alert` e `beforeunload` são aceitos sozinhos; `confirm` e `prompt` são recusados e reportados, a menos que `dialog(accept=True)` rode antes. Uma chamada à página que chega ao `timeout` da célula (padrão 30 s, máximo 300 s) falha dizendo o motivo, e as variáveis ficam; se era um site que não respondeu, o carregamento é parado e a aba volta a funcionar. Uma célula que segue além do prazo por conta própria: o worker é encerrado, `outcome_uncertain` com "REPL restarted, variables lost", e a aba continua aberta. Chamadas de uma sessão formam uma fila (FIFO).

O JSON de acessibilidade, `evaluate`, `navigate`, `click`, `type`, `network` e `intercept_*` como ações foram removidos; ações antigas respondem com o substituto (`inspect -> state`; `click/type/evaluate/navigate -> exec`).

O módulo de estado `python/ax.py` vem do browser-use **1.0.12** sem alteração (MIT, `python/ax.NOTICE`); `test/vendor_test.py` fixa o hash. Os eventos de rede/diálogo chegam por um roteador próprio, por sessão, e cada sessão Pi usa o seu daemon upstream (um daemon tem um único buffer de eventos e ler esvazia o buffer).

## Filtros, interceptação e edição

`network(method=, urlContains=, resourceType=, status=)` filtra as observações resumidas da aba (AND); tanto `network(resourceType=...)` quanto `wait_for_request(resource_type=...)` e `wait_for_response(resource_type=...)` normalizam tipos CDP sem diferenciar maiúsculas para o nome canônico e lançam `ValueError` listando os tipos válidos quando recebem um valor não reconhecido. Para inspecionar cabeçalhos e corpo sem chamar CDP diretamente, use `network_detail(request_id, include_body=False, redact_sensitive=True, max_body=65536)` (mascara cabeçalhos sensíveis como `Authorization`, `Cookie`, `Set-Cookie`, `Proxy-Authorization` e `X-API-Key` por padrão, com corpo truncado opcional; se `Network.getResponseBody` falhar com `include_body=True`, tanto `network_detail` quanto `wait_for_response` preservam metadados e cabeçalhos e retornam `responseBody: None` junto com `responseBodyError`) e `network_body(request_id, max_chars=65536)` (somente leitura via `Network.getResponseBody`, truncado a `max_chars`, que continua lançando `RuntimeError` em falha de leitura do corpo). Para tráfego de streaming em tempo real (inclusive em iframes cross-origin), use `websockets(urlContains=None, state=None)`, `websocket_frames(request_id, direction=None, limit=100, since=None, max_payload=4096, include_handshake=False, redact_sensitive=True)` (frames em ordem cronológica com `hasMore`, `totalMatched`, `sentCount`, `receivedCount`, aviso quando `totalMatched > len(frames)`, `seq` monotônico, `opcode` preservado, `truncated`/`evicted`/`totalLength` distinguindo evicção por orçamento de memória do corte por tamanho, e cabeçalhos de handshake mascarados por padrão quando `include_handshake=True`) e `sse_events(request_id=None, urlContains=None, event_name=None, limit=100, since=None, max_data=4096, include_meta=False)` (eventos incrementais de `EventSource` em buffers dedicados com `state` (`open`/`closed`/`error`), `errorMessage`, `truncated`/`evicted`/`totalLength`, aviso quando há mais eventos que `limit`, `ValueError` para `request_id` desconhecido e `{events, hasMore, totalMatched, streams}` quando `include_meta=True`, sem evicção por requisições HTTP e sem atrasar `wait_for_network_idle()`). Para modificar, simular resposta ou abortar **requisições futuras**, use regras automáticas na aba própria, dentro de uma célula:

```python
intercept([
  {
    "match": {"urlPattern": "http://127.0.0.1:PORT/api/*", "method": "POST", "urlContains": "/save"},
    "edit": {"method": "PUT", "headers": {"X-Test": "edited", "X-Remove": None}, "postData": '{"name":"example"}'},
    "maxMatches": 1,
  },
  {
    "match": {"urlPattern": "http://127.0.0.1:PORT/api/checkout"},
    "fulfill": {"status": 500, "contentType": "application/json", "body": '{"error":"down"}'},
    "maxMatches": 1,
  },
  {
    "match": {"urlPattern": "http://127.0.0.1:PORT/api/items*"},
    "abort": {"errorReason": "InternetDisconnected"},
    "maxMatches": 1,
  },
])
intercept_status()
# Execute the authorized page action, then verify page behavior, server response, and resulting state.
intercept_stop()
```

- `match` aceita glob de URL absoluto HTTP(S), trecho de URL, método (sem diferenciar maiúsculas) e `resourceType` CDP (normalizado sem diferenciar maiúsculas para o nome canônico CDP; valores não reconhecidos mantêm fallback `Fetch.enable` sem tipo e registram aviso em `warnings`). Condições são AND; ganha a primeira regra compatível ainda não esgotada. Em `Fetch.requestPaused`, Chromium pode classificar `fetch()` como **XHR**, enquanto `network` mostra **Fetch**; confira `lastResourceType` no status ou omita essa condição.
- Até 16 regras/256 KiB. `maxMatches` limita cada regra a 1 por padrão (até 100). Cada regra deve especificar exatamente uma ação: `edit`, `fulfill` ou `abort`. Sem repetição de requests passados e sem pausa manual aguardando outra chamada da ferramenta.
- `edit` substitui método, URL absoluta **da mesma origem**, corpo UTF-8 (`postData`, até 65.536 caracteres, inclusive vazio) e/ou mescla cabeçalhos sem diferenciar maiúsculas; `null` remove. Chromium recalcula tamanho do corpo. Host, Content-Length, Connection e Transfer-Encoding não podem ser editados. `postData` é substituição completa, não merge de JSON.
- `fulfill` responde localmente via `Fetch.fulfillRequest` com `status` inteiro (100–599) e campos opcionais `headers` (1–32 cabeçalhos com valores string até 8.192 caracteres, sem cabeçalhos proibidos), `contentType` (insere `Content-Type` automaticamente; recusado se `headers` já definir `Content-Type`), `body` UTF-8 (até 65.536 caracteres, enviado em base64) e `responsePhrase` (até 128 caracteres).
- `abort` falha a requisição via `Fetch.failRequest`: aceita `True` (padrão `Failed`) ou `{"errorReason": ...}` com um motivo da lista `Network.ErrorReason` do CDP (`Failed`, `Aborted`, `TimedOut`, `AccessDenied`, `ConnectionClosed`, `ConnectionReset`, `ConnectionRefused`, `ConnectionAborted`, `ConnectionFailed`, `NameNotResolved`, `InternetDisconnected`, `AddressUnreachable`, `BlockedByClient`, `BlockedByResponse`).
- Regras precisam ser paradas antes de substituir. `intercept_status()` retorna estado (`active`, `fetchEnabled`, `exhausted`), contagens (`matches`, `maxMatches`), avisos (`warnings`) e até 100 eventos em memória; mostra ação (`edit`/`fulfill`/`abort`), método, URL sem query/fragmento/credenciais, nomes dos campos, metadados seguros (`status` em `fulfill`, `errorReason` em `abort`) e confirmação CDP (`continued`, `fulfilled`, `aborted`, `skipped_cross_origin`, `uncertain`). Quando todas as regras atingem `maxMatches`, `Fetch.disable` é enviado automaticamente (`fetchEnabled: False`, `exhausted: True`) enquanto `active` permanece `True` para manter o histórico legível até `intercept_stop()`. **Não inclui valores de cabeçalhos/corpos nem regras**. Caminhos de URL ainda podem conter identificadores: trate os metadados como privados. A captura `network` existente é separada e pode conter dados da requisição.
- URL de outra origem em `edit` é ignorada e registrada como `skipped_cross_origin`, preservando a requisição original. Falha de transporte/despacho desconecta a sessão e não repete efeitos. `continued`/`fulfilled`/`aborted` só confirmam despacho CDP Fetch, não aceitação pelo servidor.
- `intercept_stop()`, fechamento da aba e EOF/shutdown liberam a conexão CDP dedicada. Morte do worker também desconecta a sessão, liberando Fetch; o próximo worker **não reinstala regras antigas**. Isso é validado no smoke local.

## Limites e segurança

- Somente endpoints CDP HTTP de loopback explícitos (`host` também vira um, na ponta local do túnel); sem autodescoberta, inicialização de perfil pessoal ou fallback cloud. O Python verifica também a origem WebSocket anunciada e recusa redirects.
- Proteção contra engano, não sandbox: `cdp()` sempre usa a sessão da aba própria; `Target.*` e `Browser.*` são recusados (aba nova só por `open`); células que importam transporte ou processos são recusadas antes de rodar; o worker recebe só um ambiente permitido (sem tokens). Exec também vale em navegadores aprovados que não são o isolado (por exemplo um perfil dedicado do Brave ou Chrome), sempre só nas abas da própria ferramenta.
- Abas de outra sessão, inclusive abas pessoais vazias, não podem ser adotadas ou fechadas. O upstream `new_tab` pode reaproveitar uma aba vazia; esta integração cria um target novo diretamente e registra sua identidade antes de navegar.
- Sem gravações contínuas, telemetria, marcadores de título, importação de cookies, login ou API paga. Capturas explícitas continuam disponíveis.
- O processo upstream mantém uma conexão por endpoint, sem aba própria. O estado/recibos de cada sessão Pi são separados. Reload perde os handles: conclua ou registre trabalho aberto antes. Não há readoção automática. Se a conexão com o navegador cai no meio da sessão, a próxima ação se liga de novo à mesma aba, pelo ID, e avisa em `note`.
- Falha/timeout/abort após despacho retorna `outcome_uncertain`; sem retry de efeitos, e uma sessão CDP expirada nunca é trocada por outra aba. O adaptador limita tempo/saída e serializa ações por sessão.
- Não é uma sandbox de autoridade: JS da página pode escrever no site e endpoints loopback podem expor dados pessoais. As permissões da tarefa, verificação de perfil/conta e confirmações continuam obrigatórias.
- Outras operações CDP ficam por `cdp()` dentro da célula, sempre presas à aba própria.

## Validação

```sh
npm run check
npm test
npm run mutations
uv run --frozen --offline python -m unittest discover -s test -p "*_test.py"
npm run smoke
```

As mesmas receitas estão em `.pi/checks.json` (incluindo `lint-comments` e `typecheck`, equivalentes a `npm run check`). O hook `.githooks/pre-commit` (ativado com `npm run hooks:install`) roda `node scripts/lint-comments.mjs` e `npx --no-install tsc --noEmit` antes de cada commit. O smoke usa pacote real via `DefaultResourceLoader` → ferramenta nativa → Python upstream → daemon → CDP → formulário HTTP local; verifica texto digitado, um POST, resultado visível, JPEG, aba sentinela intacta, recusa de aba alheia e fechamento dos recursos próprios. A edição é confirmada pelo servidor local (URL, método, cabeçalhos, corpo Unicode); também cobre variáveis por aba, recusas do guarda, diálogos, prazo estourado com reinício do REPL, filtros, limite de aplicações, URL de outra origem recusada, parada, EOF e morte do worker sem replay. Sem provedor/modelo. No Linux ele não roda o `start`: duas sessões abrem ao mesmo tempo e têm de receber o mesmo navegador. Os testes e o smoke ignoram `PI_BROWSER_HARNESS_PROFILE` e `PI_BROWSER_HARNESS_PROXY` do ambiente, para nunca abrir o perfil com logins. Artefatos ficam fora do Git em `../local-validation/runs/browser-harness/` (ou `PI_BROWSER_HARNESS_EVIDENCE`). Windows/Edge local validado; CI testa Windows/Linux, macOS depende de validação na máquina alvo.

## Origem

Implementação Pi própria, não um fork integral. Atribuição: browser-harness, Browser Use, licença MIT; upstream inspecionado em `7080b112d508459236a4124d874637f980b44ba3`. O pacote Python distribuído é fixado em `pyproject.toml`, com hashes no `uv.lock`. Sem serviço externo.

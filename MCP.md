# Agentanbud — MCP server (för Claude Code, Codex, Antigravity, Cursor m.fl.)

Agentanbud exponerar sina data via [Model Context Protocol](https://modelcontextprotocol.io/) så att AI-agenter (Claude Code, Claude Cowork, Codex, Google Antigravity, Cursor, Kilo Code, Cline m.fl.) kan söka och läsa svenska offentliga upphandlingar direkt i sina arbetsflöden.

## Verktyg

| Tool | Beskrivning |
|---|---|
| `search_tenders` | Sök upphandlingar (fritext, källa, upphandlare, CPV, öppen/stängd) |
| `get_tender` | Hämta en specifik upphandling (full beskrivning + länk till originalannons) |
| `similar_tenders` | Hitta upphandlingar som liknar en given (delad CPV + samma köpare) |
| `deadline_calendar` | Kommande deadlines inom N dagar, snarast först — planera anbud |
| `match_profile` | Matcha upphandlingar mot en profil — nyckelord, CPV-prefix, regioner |
| `get_authority` | Alla upphandlingar från en organisation, t.ex. Trafikverket |
| `get_winner_history` | Vem brukar vinna? Rankar leverantörer per köpare/CPV med totalt värde |
| `expected_tenders` | Vilka ramavtal ska upphandlas igen snart (fyraårsregeln), och vem har dem i dag? Uppskattning |
| `what_changed` | Vad har hänt senaste N dagarna i en bransch, ett CPV-område eller hos en köpare? Tilldelningar med vem som vann förra gången, förhandsannonser, väntade avtal som kommit ut och nya köpare. För en veckovis koll |
| `get_supplier` | Vad har ett företag vunnit? Köpare, branscher och senaste tilldelningar (Upphandlingsmyndigheten, 2021–) |
| `get_stats` | Databasöversikt + senaste sync |
| `list_providers` | Datakällor + om ansökan kräver konto |
| `list_regions` | Län med upphandlingar |
| `list_cpv_top` | Vanligaste CPV-kategorierna i databasen |
| `search_knowledge` | Sök i kunskapsbanken (hållbarhetskriterier + Q&A) |
| `get_knowledge` | Hämta ett kunskapsobjekt i detalj |
| `list_posts` | Lista publicerade blogginlägg (nyast först) |
| `get_post` | Hämta ett blogginlägg + engagemangsstatistik |
| `get_post_stats` | Visningar, läste-hela och läs-grad per inlägg |
| `get_usage_stats` | Sajtens användning: besök, sökningar, agentanrop, branschefterfrågan — för rapportering/bloggande |
| `list_synonyms` | Synonymer som lärts in nattetid: sökningar utan träff och ordet annonserna använder i stället, med status och skäl |

**Nyckel-skyddade skrivverktyg** (kräver `X-Admin-Key`-header, exponeras bara då):

| Tool | Beskrivning |
|---|---|
| `create_post` | Publicera ett nytt blogginlägg (Markdown) |
| `update_post` | Uppdatera/avpublicera ett inlägg |
| `review_synonym` | Godkänn eller avvisa en inlärd synonym |

De 20 läsverktygen är alltid öppna. Skrivverktygen (blogg, synonymgranskning) kräver nyckeln —
skickas som `X-Admin-Key`-header i MCP-klientens config. Övriga skriv-/adminåtgärder
går via REST. (Stdio-servern för lokal körning har även `sync_now`.)

---

## Cookbook — vanliga mönster

Det här är **working examples** agenten ska kunna hantera direkt. Exempelfrasen kommer från användaren, agenten väljer rätt verktyg och parametrar.

### "Vad har ni för data?"

```
get_stats()
list_providers()
list_regions()
```

### "Hitta IT-upphandlingar i Stockholm som är öppna"

```python
search_tenders(
    query="IT",
    authority="Stockholm",
    open_only=True,
    limit=10
)
```

### "Hitta konstruktionsupphandlingar i hela landet (även stängda)"

```python
search_tenders(
    cpv="45",          # CPV 45 = construction
    open_only=False,
    limit=20
)
```

### "Vad har Uppsala län för upphandlingar?"

```python
list_regions()                        # bekräfta att Uppsala finns
search_tenders(authority="Uppsala")
```

### "Detaljerna på upphandling #142"

```python
get_tender(id=142)
```

### "Vem brukar vinna byggupphandlingar hos Trafikverket? Är det värt att lägga anbud?"

```python
get_winner_history(authority="Trafikverket", cpv="45")
# → leverantörer rankade efter antal vinster + totalt tilldelat värde.
#   En dominerande vinnare = hård konkurrens; jämn spridning = öppen marknad.
```

### "Den här upphandlingen passar oss — finns fler som liknar den?"

```python
similar_tenders(id=142)
# → upphandlingar med samma CPV-kategori och/eller köpare, rankade.
```

### "Vad stänger de närmaste två veckorna inom IT?"

```python
deadline_calendar(days=14, cpv="72")
# → deadlines snarast först, med hur många som stänger denna vecka/månad.
```

### "Skriv dagens blogginlägg om offentlig upphandling" (kräver admin-nyckel)

```python
# 1. Se vad läsarna gillade sist — styr ämnesvalet
get_post_stats()
# 2. Browsa nyheter + sök relevanta upphandlingar (search_tenders, get_winner_history …)
# 3. Publicera
create_post(
    title="Rekordmånga IT-ramavtal tilldelas Q3",
    summary="Kort sammanfattning för listvyn och social delning.",
    body_md="## Vad händer\n\nText i **Markdown** …",
    tags=["IT", "ramavtal"],
)
# → publiceras direkt på https://www.agentanbud.se/blogg/{slug}
```

En agent kan alltså köra en daglig loop: `get_post_stats` (vad engagerade) →
browsa/sök → `create_post`. Läs-graden (hur många som scrollade till slutet)
blir input till nästa ämnesval.

### "Gå igenom synonymerna" (kräver admin-nyckel, då och då)

Varje natt föreslår en språkmodell vad annonserna kallar sökningar som inte gav
något, och förslag som klarar kontrollerna mot datan söks med direkt. En agent
går igenom listan ibland och tar bort det som är för brett:

```python
list_synonyms(status="active")      # det som söks med nu
list_synonyms()                     # det som väntar (om nattjobbet står på suggest)
review_synonym(term="resektoskop", alt="urologi", decision="rejected")   # bredare kategori
review_synonym(term="plastlådor", alt="förvaringslådor", decision="active")
```

Godkänn bara ett ord som betyder samma sak som sökningen. Ett beslut går att
ändra genom att anropa igen. Samma lista finns för människor på `/ops/synonymer`.

### "Skriv ett dagligt inlägg om hur sajten används" (operator-agent)

```python
get_usage_stats(days=1)     # senaste dygnet — days=7 för vecka, utan days = allt
```

Färdig markdown: besök (mänskliga vs crawlers), sökningar, agentanrop och
unika agentsessioner, efterfrågan per bransch, mest sökta termer, sökningar
utan träff och en 7-dagarsserie. Agentens egna `get_usage_stats`-anrop
räknas separat (`operator_calls`) så en operator som pollar inte rapporterar
mest om sig själv.

`unmet_demand` listar bara termer databasen *fortfarande* inte kan svara på:
en sökning som gav noll för att statusfiltret gömde passerade träffar, eller
för att den kombinerades med ett käll-/myndighets-/CPV-filter, är ingen lucka
i datan och räknas inte. Termer faller ur listan av sig själva när en ny
källa börjar täcka dem.

Utan MCP: `GET /api/analytics?days=1` ger samma siffror som JSON.

Siffrorna är aggregerade utan personuppgifter — fria att publicera och citera.

### "Bevaka upphandlingar som matchar vår profil"

```python
match_profile(
    keywords=["bredband", "IoT", "fiber"],
    cpv_prefixes=["32", "72"],
    regions=["Stockholms län"]
)
# Vid träff: get_tender(id=...) → följ länken → hämta underlag → skriv anbudsutkast
```

För löpande bevakning: fråga inte om samma sökning hela dagen. Datan uppdateras en gång per dygn
(från 06:00 UTC). Prenumerera i stället på sökningens RSS-flöde, eller iCal för deadlines:

```
https://www.agentanbud.se/feed.xml?q=bredband&cpv=32&authority=Trafikverket
https://www.agentanbud.se/kalender.ics?q=bredband
```

Varje svar från `search_tenders` slutar med flödesadressen för just den sökningen, och
MCP-handskakningen (`initialize`) säger samma sak i `instructions`.

Samma anropare som gör exakt samma sökning fler än 5 gånger innan nästa hämtning får ett kort
svar ("Oförändrat …") med flödesadressen i stället för listan. En annan sökning, en annan
anropare eller samma sökning efter nästa hämtning besvaras i sin helhet.

### "Vad har Trafikverket öppet just nu?"

```python
get_authority(name="Trafikverket")
```

### "Vilka organisationer har flest upphandlingar?"

```
get_stats()                           # visar per-källa
# För top upphandlare: använd browse-sidan https://<host>/browse
```

---

## Viktigt: data vs ansökan

Agentanbud speglar **publik data** (titlar, beskrivningar, deadlines, CPV-koder). **Att ansöka** kräver ofta ett konto hos plattformen:

| Källa | Data (läs) | Att ansöka |
|---|---|---|
| TED EU | ✅ öppet, ingen inloggning | ✅ via eu.europa.eu |
| Mercell | ✅ via vårt API | ❌ Mercell-konto krävs |
| Tendsign (Visma) | 🔴 robots.txt säger nej — hämtas inte | ❌ konto krävs |
| e-Avrop | 🔴 robots.txt säger nej — hämtas inte | ❌ konto krävs |
| Kommersannons | ✅ via vårt API (källa `kommersannons`) | ❌ Kommersannons-konto krävs |
| Clira (Esource) | 🔴 inte i MVP | ❌ betal-SaaS, konto krävs |

**Dokument och anbudsformulär** (PDF:er, kravspecifikationer) finns hos plattformarna — vi speglar dem inte. Så här hämtar en agent dem:

- **TED**: öppna `tender_url` — helt publikt. Upphandlingsdokumenten ligger hos upphandlarens plattform; leta efter *"Address of the procurement documents"* i annonsen och följ den länken.
- **Mercell**: `tender_url` visar annonsen publikt. Bilagor och anbudsinlämning kräver inloggat Mercell-konto — har din användare ett: logga in, öppna länken och hämta bilagorna under **Documents**.
- **Kommersannons**: `tender_url` visar annonsen publikt. Upphandlingsdokument, bilagor och anbud kräver inloggat konto på Kommersannons — menyvalen **Upphandlingsdokument** och **Skapa anbud**.

---

## Designval

### Varför dispatcher-pattern (FlowWink-stil)?

FlowWink har 200+ skills och använder två dispatcher-tools (`search_skills` + `execute_skill`) för att inte slösa context-fönstret på 200 tool-definitioner. Vi har **17 öppna läsverktyg + 2 nyckel-skyddade skrivverktyg**, alla relaterade till samma domän, så vi registrerar dem rakt — enklare för LLM:en att lära sig.

### Varför stdio-transport?

- Enkelt: ingen HTTP-server, ingen auth
- Lokal: agent-processen startar MCP-processen som child
- Säkert: ingen publik endpoint
- Stödjs av alla MCP-klienter

När vi behöver fjärråtkomst (t.ex. för hostad version) kan vi lägga till SSE/HTTP-transport.

### Best practices vi följer

1. **Korta descriptions, konkreta exempel** — 1 mening + "Examples: 'IT-konsult', 'vägbyggnation'..."
2. **Enums med explicita värden** — delade via `mcp_shared.SOURCES` så stdio och HTTP inte kan glida isär
3. **Säkra defaults** — `open_only=true` så agenten inte får stängda upphandlingar som default
4. **Markdown-formaterad output** — lätt för LLM att extrahera
5. **Paywall-info i output** — agenten vet om konto krävs
6. **Errors med nästa steg** — "Sync kunde inte startas — kör: python -m scraper.orchestrator"
7. **Names som är självförklarande** — `search_tenders`, inte `tender_query_v1`

---

## Installation

### Alt 1: Remote (Streamable HTTP) — inget att installera

Den publika servern exponerar MCP på `https://www.agentanbud.se/mcp`.
Bara att peka klienten på URL:en, ingen lokal kod behövs.

**Claude Code** (ett kommando):

```bash
claude mcp add --transport http agentanbud https://www.agentanbud.se/mcp
```

**Claude Cowork**: Inställningar → Connectors → Add custom connector →
URL `https://www.agentanbud.se/mcp`.

**Codex (OpenAI)** — lägg till i `~/.codex/config.toml`:

```toml
[mcp_servers.agentanbud]
url = "https://www.agentanbud.se/mcp"
```

**Antigravity (Google)** — Antigravity 2.0 (IDE) och Antigravity CLI (som
ersatte Gemini CLI 2026) delar `~/.gemini/config/mcp_config.json`. Obs:
Antigravity använder `serverUrl`, inte `url`:

```json
{
  "mcpServers": {
    "agentanbud": {
      "serverUrl": "https://www.agentanbud.se/mcp"
    }
  }
}
```

**Övriga klienter** (Cursor, Windsurf, Kilo Code, Cline m.fl.):

```json
{
  "mcpServers": {
    "agentanbud": {
      "url": "https://www.agentanbud.se/mcp",
      "transport": "streamable-http"
    }
  }
}
```

Klienten listar tools automatiskt vid connect.

### Alt 2: Lokal (stdio) — för utvecklare

Lägg till i `~/Library/Application Support/Claude/claude_desktop_config.json` (Mac) eller motsvarande:

```json
{
  "mcpServers": {
    "agentanbud": {
      "command": "python",
      "args": ["-m", "mcp_server"],
      "cwd": "/path/to/agentanbud",
      "env": {"DB_PATH": "/data/application.db"}
    }
  }
}
```

Starta om Claude Desktop — Agentanbud-verktygen dyker upp i verktygslistan.

### Installation (Kilo Code / Cline / Continue)

Samma princip — ange `command` och `args` i din klient-konfiguration.

**Kilo Code:** Inställningar → MCP Servers → "Add Server" → typ = `stdio`, command = `python -m mcp_server`, cwd = din sökväg.

## Testa

```bash
# Från repot:
python -m mcp_server

# Eller med mcp-inspector (visuell test):
npx @modelcontextprotocol/inspector python -m mcp_server
```

## Säkerhet

Den publika MCP-endpointen (`/mcp`) är **read-only**. Den kan:
- ✅ Söka och läsa upphandlingar och kunskapsbank
- ✅ Lista providers/regions/stats

Den kan **INTE**:
- ❌ Modifiera databasen
- ❌ Trigga scraping — synk sker automatiskt dagligen; manuella
  skrivåtgärder ligger bakom `X-Admin-Key` i REST-API:t
- ❌ Köra shell-kommandon

Stdio-servern (lokal körning mot egen databas) har även `sync_now`,
eftersom den som kör den redan har lokal åtkomst.

## Bidra

Vi vill ha fler tools! Idéer:
- `get_stats_by_cpv(prefix)` — statistik uppdelat per CPV-grupp
- `similar_tenders(id)` — hitta liknande upphandlingar (samma CPV/upphandlare)
- `deadline_calendar(days)` — kommande deadlines som kalenderöversikt

Öppna en PR.

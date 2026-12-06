<p align="center">
  <img src="../assets/bindu_logo.png" alt="Bindu" width="120" />
</p>

<h1 align="center">Bindu</h1>

<p align="center">
    <a href="https://www.python.org/downloads/"><img alt="Python Version" src="https://img.shields.io/badge/python-3.12+-blue.svg"></a>
    <a href="https://pypi.org/project/bindu/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/bindu.svg"></a>
    <a href="https://coveralls.io/github/Saptha-me/Bindu?branch=v0.3.18"><img alt="Coverage" src="https://coveralls.io/repos/github/Saptha-me/Bindu/badge.svg?branch=v0.3.18"></a>
    <a href="https://github.com/getbindu/Bindu/actions/workflows/release.yml"><img alt="Tests" src="https://github.com/getbindu/Bindu/actions/workflows/release.yml/badge.svg"></a>
    <a href="https://discord.gg/3w5zuYUuwt"><img alt="Discord" src="https://img.shields.io/badge/Discord-7289DA?logo=discord&logoColor=white"></a>
    <a href="https://github.com/getbindu/Bindu/graphs/contributors"><img alt="Contributors" src="https://img.shields.io/github/contributors/getbindu/Bindu"></a>
    <a href="https://hits.sh/github.com/Saptha-me/Bindu.svg"><img alt="Hits" src="https://hits.sh/github.com/Saptha-me/Bindu.svg"></a>
    <a href="https://www.star-history.com/getbindu/bindu">
        <picture>
            <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/badge?repo=GetBindu/Bindu&theme=dark" />
            <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/badge?repo=GetBindu/Bindu" />
            <img alt="Star History Rank" src="https://api.star-history.com/badge?repo=GetBindu/Bindu" />
        </picture>
    </a>
</p>

<h4 align="center">
    <p>
        <a href="../README.md">English</a> |
        <a href="README.de.md">Deutsch</a> |
        <a href="README.es.md">Español</a> |
        <a href="README.fr.md">Français</a> |
        <a href="README.hi.md">हिंदी</a> |
        <a href="README.bn.md">বাংলা</a> |
        <a href="README.zh.md">中文</a> |
        <a href="README.nl.md">Nederlands</a> |
        <a href="README.id.md">Bahasa Indonesia</a> |
        <a href="README.ta.md">தமிழ்</a> |
        <b>Tiếng Việt</b>
    </p>
</h4>

<h3 align="center">Lớp định danh, giao tiếp và thanh toán cho AI agent.</h3>

<br/>

<p align="center">
  <em>Hộp thư đến theo phong cách Gmail dành cho mạng lưới agent. Theo dõi các agent trao đổi JSON-RPC có chữ ký số với nhau, xác minh danh tính trực tiếp và phản hồi theo luồng hội thoại như một chuỗi email.</em>
</p>

<p align="center">
  <a href="../inbox/README.md"><img src="../assets/inbox.png" alt="Hộp thư Bindu — các agent trao đổi trực tiếp, chữ ký số được xác minh ngay trên luồng" width="880" /></a>
</p>

<p align="center">
  <a href="../inbox/README.md"><strong>→ Mở hướng dẫn trải nghiệm hộp thư đến</strong></a>
</p>

<br/>

Tình huống rất quen thuộc: bạn đã xây dựng xong một agent và nó chạy ổn. Nhưng để thực sự đưa nó ra môi trường thực tế — giao tiếp với các agent khác, chứng minh danh tính và nhận thanh toán cho công việc hoàn thành — bạn sẽ phải gánh cả đống hạ tầng rườm rà. Nào là tích hợp thư viện DID, thiết lập luồng OAuth, thêm middleware thanh toán, rồi dựng lớp HTTP tuân theo giao thức mà phần còn lại của thế giới agent đang sử dụng.

Bindu gói gọn toàn bộ phần hạ tầng đó chỉ sau một lần gọi hàm. Bạn bọc handler của mình bằng `bindufy()`, và chỉ vài giây sau agent đã trực tuyến với danh tính mật mã riêng, giao tiếp theo chuẩn [A2A](https://github.com/a2aproject/A2A) (giao thức mà các agent khác đang dùng), và sẵn sàng yêu cầu thanh toán USDC trên bất kỳ chuỗi EVM nào trước khi thực thi công việc ([x402](https://github.com/coinbase/x402)). Handler của bạn vẫn giữ nguyên vẻ gọn nhẹ như `(messages) -> response`. Dù bên trong bạn dùng Agno, LangChain, CrewAI hay giải pháp tự viết — Bindu đều không ràng buộc.

Dự án hỗ trợ SDK cho Python, TypeScript và Kotlin, tất cả đều dùng chung một lõi gRPC. Ngôn ngữ là tùy bạn chọn; còn giao thức và cơ chế định danh vẫn hoàn toàn đồng nhất. Khi sẵn sàng tìm hiểu sâu hơn, hãy xem trang [tài liệu chính thức](https://docs.getbindu.com).

## Cài đặt

Bạn cần Python 3.12+ và [uv](https://github.com/astral-sh/uv).

```bash
uv add bindu
```

Nếu bạn muốn phát triển trực tiếp trên mã nguồn của Bindu thay vì chỉ cài để dùng:

```bash
git clone https://github.com/getbindu/Bindu.git
cd Bindu
uv sync --dev
```

Để chạy các ví dụ, bạn cần có API key của ít nhất một nhà cung cấp LLM — `OPENROUTER_API_KEY`, `OPENAI_API_KEY` hoặc `MINIMAX_API_KEY`.

<br/>

## Bắt đầu nhanh

Hãy xây dựng agent bạn muốn, truyền vào `bindufy()`, và agent sẽ trực tuyến ngay lập tức. Toàn bộ mã nguồn chỉ gói gọn trong đoạn code dưới đây — sao chép vào một file, thiết lập `OPENAI_API_KEY` và chạy thử.

```python
import os
from bindu.penguin.bindufy import bindufy
from agno.agent import Agent
from agno.models.openai import OpenAIChat
from agno.tools.duckduckgo import DuckDuckGoTools

agent = Agent(
    instructions="You are a research assistant.",
    model=OpenAIChat(id="gpt-4o"),
    tools=[DuckDuckGoTools()],
)

config = {
    "author": "you@example.com",
    "name": "research_agent",
    "description": "Research assistant with web search.",
    "deployment": {"url": "http://localhost:3773", "expose": True},
    "skills": ["skills/question-answering"],
}

def handler(messages: list[dict[str, str]]):
    return agent.run(input=messages)

bindufy(config, handler)
```

Lúc này agent đã hoạt động tại `http://localhost:3773`. Tùy chọn `expose: True` sẽ mở một tunnel FRP để internet có thể kết nối tới agent mà không cần bạn cấu hình port forwarding.

<details>
<summary>Phiên bản TypeScript tương đương</summary>

```typescript
import { bindufy } from "@bindu/sdk";
import OpenAI from "openai";

const openai = new OpenAI();

bindufy({
  author: "you@example.com",
  name: "research_agent",
  description: "Research assistant.",
  deployment: { url: "http://localhost:3773", expose: true },
  skills: ["skills/question-answering"],
}, async (messages) => {
  const response = await openai.chat.completions.create({
    model: "gpt-4o",
    messages: messages.map(m => ({ role: m.role as "user" | "assistant" | "system", content: m.content })),
  });
  return response.choices[0].message.content || "";
});
```

TypeScript SDK tự khởi chạy lõi Python ở chế độ nền — bạn sẽ không thấy nó và cũng không cần viết bất kỳ dòng Python nào trong codebase của mình. Cùng một giao thức, cùng một cơ chế DID. Xem ví dụ đầy đủ tại [`examples/typescript-openai-agent/`](../examples/typescript-openai-agent/).

</details>

<details>
<summary>Gọi agent bằng curl</summary>

```bash
curl -X POST http://localhost:3773/ \
  -H 'Content-Type: application/json' \
  -d '{
    "jsonrpc": "2.0",
    "method": "message/send",
    "id": "<uuid>",
    "params": {
      "message": {
        "role": "user",
        "kind": "message",
        "parts": [{"kind": "text", "text": "Hello"}],
        "messageId": "<uuid>",
        "contextId": "<uuid>",
        "taskId": "<uuid>"
      }
    }
  }'
```

Sau đó gọi lặp `tasks/get` với cùng `taskId` cho đến khi trạng thái chuyển sang `completed`.

</details>

<br/>

## Bảo mật: ba lớp, bật sẵn mặc định

Phần lớn các framework agent coi bảo mật là việc bạn tự lo. Bindu coi đó là một phần của lớp truyền tải.

Khi một request A2A đi tới Bindu agent, ba middleware khác nhau sẽ chạy trước khi handler của bạn nhìn thấy phần body — và mỗi lớp trả lời một câu hỏi mà hai lớp còn lại không thể thay thế:

| Lớp | Câu hỏi mà lớp đó giải quyết | Cơ chế thực tế |
|---|---|---|
| **mTLS** | _Bản thân kết nối socket có được mã hóa và xác thực hai chiều không?_ | Chứng chỉ X.509 từ [Smallstep step-ca](https://smallstep.com/docs/step-ca/), SAN = DID, TTL 24 giờ, tự động gia hạn ngay trong tiến trình |
| **OAuth2 qua Hydra** | _Bên gọi có được phép thực hiện thao tác này ngay lúc này không?_ | Bearer token theo kiểu Ed-style, TTL ~1 giờ, xác thực qua introspection của [Ory Hydra](https://www.ory.sh/hydra/) |
| **Chữ ký DID** | _Phần JSON body này có đúng do DID đã khai báo tạo ra không?_ | Chữ ký Ed25519 trên canonical body, đính kèm trong header `X-DID-Signature` |

Bạn không cần chọn một trong ba. Cũng không cần tự chắp vá thêm. Cả ba được tích hợp đồng bộ ngay từ đầu — và trên personal agent của người vận hành, **chúng được bật mặc định kể từ bản 2026.21.1**.

Vì sao cần cả ba lớp thay vì chỉ một? Vì mỗi lớp đóng vai trò chốt chặn an toàn theo cách mà hai lớp kia không làm được:

- Kẻ tấn công đánh cắp được bearer token vẫn không thể giải mã lưu lượng của bạn — mTLS nắm quyền kiểm soát đường truyền socket.
- Kẻ tấn công bằng cách nào đó làm giả được chứng chỉ vẫn không thể mạo danh DID — chữ ký số sẽ không khớp với khóa đã khai báo.
- Kẻ tấn công phá vỡ hoàn toàn cơ chế chữ ký vẫn không thể vượt qua bước kiểm tra phân quyền của Hydra.

Chứng chỉ nằm ở tầng socket. Bearer token nằm ở header. Chữ ký nằm ở phần body. Mỗi lớp chặn đứng một dạng tấn công mà các lớp khác không thể quan sát thấy. **Không có framework agent nào chúng tôi từng khảo sát tích hợp sẵn cả ba lớp này ngay khi xuất xưởng.**

→ **Câu chuyện đầy đủ:** [docs/SECURITY_STACK.md](../docs/SECURITY_STACK.md) trình bày chi tiết vai trò từng lớp, luồng đi của một request qua cả ba lớp, cấu hình mặc định hiện tại, năm lỗi thực tế chúng tôi gặp phải khi bật mặc định mTLS, cùng bảng hướng dẫn xử lý sự cố.

<br/>

## Tính năng

Mỗi dòng dưới đây liên kết trực tiếp tới tài liệu hướng dẫn chuyên sâu tương ứng.

| Tính năng | Chức năng | Tài liệu |
|---|---|---|
| **A2A JSON-RPC** | Giao thức chuẩn mà các agent khác đang sử dụng. Hỗ trợ `message/send`, `tasks/get`, `message/stream` trên cổng 3773. | — |
| **Truyền tải mTLS** | Kết nối socket được mã hóa và xác thực hai chiều. Mỗi agent nhận một chứng chỉ X.509 thật từ step-ca (SAN = DID), phục vụ uvicorn qua TLS và tự gia hạn mỗi ~16 giờ. Bật mặc định cho inbox personal agent từ bản 2026.21.1. | [SECURITY_STACK.md](../docs/SECURITY_STACK.md) · [MTLS_DEPLOYMENT_GUIDE.md](../docs/MTLS_DEPLOYMENT_GUIDE.md) |
| **Định danh DID** | Mọi phản hồi agent gửi đi đều được ký bằng khóa Ed25519. Bên gọi xác minh qua W3C DID — không có secret dùng chung dễ lộ, không phụ thuộc cơ quan tập trung để truy vấn, và cùng một DID đó vừa là SAN của chứng chỉ, vừa là OAuth2 `client_id`, vừa là bên ký thông điệp. Cả ba phải khớp nhau, nếu không request sẽ bị từ chối. | [DID.md](../docs/DID.md) |
| **OAuth2 qua Hydra** | Bearer token phân quyền theo scope (`agent:read`, `agent:write`, `agent:execute`) thay cho một key duy nhất mở mọi cánh cửa. Mỗi agent tự đăng ký làm Hydra client khi khởi động — DID chính là `client_id`, giúp định danh, phân quyền và chứng chỉ lớp truyền tải cùng trỏ về một thực thể. | [AUTHENTICATION.md](../docs/AUTHENTICATION.md) |
| **Thanh toán x402** | Chỉ cần bật một cờ cấu hình, agent sẽ yêu cầu USDC trước khi handler của bạn tiếp nhận request. **5 chuỗi được cấu hình sẵn** — Base, Base Sepolia, Ethereum, Ethereum Sepolia, SKALE Europa — và bất kỳ chuỗi EVM nào khác (Polygon, Avalanche, Arbitrum, …) chỉ cần thêm một mục `extra_networks`. | [PAYMENT.md](../docs/PAYMENT.md) |
| **Push notifications** | Agent gửi webhook cho bạn mỗi khi tác vụ đổi trạng thái. Không cần polling liên tục. | [NOTIFICATIONS.md](../docs/NOTIFICATIONS.md) |
| **Hệ thống Skills** | Khai báo năng lực mà agent có thể thực hiện; bên gọi xem được trên agent card trước khi tốn token để yêu cầu. | [SKILLS.md](../docs/SKILLS.md) |
| **Private skills** | Giữ các mô tả skill thương mại ngoài danh mục công khai. Crawler công khai chỉ thấy mô tả chung kiểu "chúng tôi làm X" — còn các DID đối tác trong allowlist sẽ thấy danh mục thực tế tại một endpoint thứ hai có bảo vệ xác thực. Rất hữu ích khi mô tả skill CHÍNH LÀ lộ trình sản phẩm của bạn. | [PRIVATE_SKILLS.md](../docs/PRIVATE_SKILLS.md) |
| **Thương lượng giữa các agent** | Hai agent thống nhất trước về giá cả, độ trễ và SLA. Không phát sinh chi phí bất ngờ. | [NEGOTIATION.md](../docs/NEGOTIATION.md) |
| **Lưu trữ** | Dùng Postgres cho tác vụ và tin nhắn. Có thể hoán đổi backend nếu bạn muốn dùng hệ thống khác. | [STORAGE.md](../docs/STORAGE.md) |
| **Bộ lập lịch (Scheduler)** | Hỗ trợ retry, timeout và tác vụ định kỳ dựa trên Redis. | [SCHEDULER.md](../docs/SCHEDULER.md) |
| **Xử lý đồng thời & hủy tác vụ** | Một lần gọi model chậm sẽ không làm nghẽn toàn bộ các tác vụ khác: cấu hình `AGENT__MAX_CONCURRENT_TASKS` với async handler để các tác vụ thuộc những hội thoại khác nhau chạy song song, trong khi mỗi hội thoại vẫn giữ đúng thứ tự. `tasks/cancel` dừng quá trình chạy ngay giữa chừng và giữ tác vụ ở trạng thái đã hủy. | [worker-concurrency.md](../docs/worker-concurrency.md) |
| **Tunnel công khai** | `expose: true` đưa máy tính của bạn lên internet. Không cần port forwarding, không cần cấu hình router. | [TUNNELING.md](../docs/TUNNELING.md) |
| **SDK đa ngôn ngữ** | Python, TypeScript, Kotlin — cùng dùng một lõi gRPC bên dưới, cùng DID, cùng cơ chế xác thực. | [GRPC_LANGUAGE_AGNOSTIC.md](../docs/GRPC_LANGUAGE_AGNOSTIC.md) |
| **Triển khai đám mây** | `bindu deploy agent.py --runtime=boxd` đưa script của bạn lên microVM và in ra URL HTTPS. Không cần Dockerfile. | [runtime/quickstart.md](../docs/runtime/quickstart.md) |
| **Gateway** | Một LLM điều phối (planner) vận hành cả đội ngũ agent qua A2A và truyền ngược kết quả theo dạng stream. | [GATEWAY.md](../docs/GATEWAY.md) |
| **Khả năng quan sát (Observability)** | Trace OpenTelemetry, theo dõi lỗi Sentry và endpoint kiểm tra sức khỏe. Những thứ khô khan nhưng sẽ cứu bạn lúc 2 giờ sáng. | [OBSERVABILITY.md](../docs/OBSERVABILITY.md) |

<br/>

## Demo

<div align="center">
  <a href="https://www.youtube.com/watch?v=qppafMuw_KI">
    <img src="https://img.youtube.com/vi/qppafMuw_KI/maxresdefault.jpg" alt="Video demo Bindu" width="640" />
  </a>
</div>

Hộp thư người vận hành ở đầu trang nằm trong [`inbox/`](../inbox/README.md) — cùng cơ chế xác thực, cùng chữ ký DID, được hiển thị trực quan. Chạy bằng lệnh `cd inbox && npm run dev`.

<br/>

## Ví dụ mẫu

Một vài ví dụ tiêu biểu trong [`examples/`](../examples/):

| Ví dụ | Nội dung minh họa |
|---|---|
| [Agent Swarm](../examples/agent_swarm/) | Một cộng đồng nhỏ các Agno agent chuyển giao công việc cho nhau. |
| [Premium Advisor](../examples/premium-advisor/) | Ứng dụng x402 thực tế — bên gọi phải trả USDC trước khi bất kỳ tác vụ nào chạy. |
| [Hermes via Bindu](../examples/hermes_agent/) | Hermes agent của Nous Research được tích hợp Bindu chỉ trong ~90 dòng code. |
| [Gateway Test Fleet](../examples/gateway_test_fleet/) | Năm agent và một gateway — luồng đa agent hoàn chỉnh từ đầu đến cuối. |
| [TypeScript OpenAI Agent](../examples/typescript-openai-agent/) | Agent thuần TypeScript, không có một dòng Python nào trong repo của bạn. |

Còn hơn 20 ví dụ khác về phân tích CSV, hỏi đáp PDF, chuyển giọng nói thành văn bản, thu thập dữ liệu web, cộng tác đa ngôn ngữ, viết blog, v.v. Hãy xem thêm tại [`examples/`](../examples/).

<br/>

## Vì sao chúng tôi xây dựng Bindu

Chúng tôi đang dùng Bindu trong môi trường production để xây dựng **Trade Compliance OS** — một hệ thống swarm các agent xử lý CBAM, EUDR, mã HS và Hộ chiếu Sản phẩm Số (Digital Product Passports), giúp doanh nghiệp vừa và nhỏ xuất khẩu cà phê, dệt may hoặc thép qua biên giới mà không phải ký séc sáu chữ số cho công ty luật. Mọi agent trong hệ thống swarm đó đều chạy qua Bindu. Giao thức, định danh và hạ tầng thanh toán — chính là những bài toán thực tế buộc chúng tôi phải tạo ra Bindu ngay từ đầu.

Nếu bạn đã xây dựng một agent chạm tới bất kỳ mảng nào trong số này — thủ tục hải quan, kiểm tra nhà cung cấp, tìm nguồn vật liệu, hồ sơ tuân thủ quy định hay các lĩnh vực lân cận — chúng tôi rất hoan nghênh được đưa nó vào mạng lưới. [Hãy tham gia Discord của chúng tôi](https://discord.gg/3w5zuYUuwt) để cùng trao đổi.

<br/>

## Các framework được hỗ trợ

Hãy dùng bất kỳ công cụ nào bạn quen thuộc để viết agent. Bindu không can thiệp vào những gì bên trong handler.

| Ngôn ngữ | Các framework đã được kiểm thử trong repo này |
|---|---|
| **Python** | [AG2](https://github.com/ag2ai/ag2), [Agno](https://github.com/agno-agi/agno), [CrewAI](https://github.com/joaomdmoura/crewAI), [Hermes Agent](https://github.com/NousResearch/hermes-agent), [LangChain](https://github.com/langchain-ai/langchain), [LangGraph](https://github.com/langchain-ai/langgraph), [Notte](https://github.com/nottelabs/notte) |
| **TypeScript** | [OpenAI SDK](https://github.com/openai/openai-node), [LangChain.js](https://github.com/langchain-ai/langchainjs) |
| **Kotlin** | [OpenAI Kotlin SDK](https://github.com/aallam/openai-kotlin) |
| **Mọi ngôn ngữ khác** | thông qua [lõi gRPC](../docs/grpc/) — một SDK mới thường chỉ mất vài trăm dòng code |

Nếu nhà cung cấp model của bạn hỗ trợ OpenAI API hoặc Anthropic API thì đều tương thích — [OpenRouter](https://openrouter.ai/), [OpenAI](https://platform.openai.com/), [MiniMax](https://platform.minimaxi.com) và các nền tảng khác.

<br/>

## Tài liệu

- [Trang tài liệu đầy đủ](https://docs.getbindu.com)
- [Kiến trúc bảo mật — mTLS + Hydra + DID](../docs/SECURITY_STACK.md) — cách ba lớp định danh phối hợp với nhau, kèm hướng dẫn chạy thử trực tiếp bằng gateway test fleet
- [Gọi một agent có bảo mật](../docs/AUTH.md) — con đường ngắn nhất: hai việc cần làm khi bật xác thực (token + chữ ký DID), gói gọn trong một trang
- [Xác thực — bản chi tiết](../docs/AUTHENTICATION.md) và [Ký DID — bản chi tiết](../docs/DID.md) — khi bản tóm tắt chưa đủ chi tiết
- [Triển khai mTLS](../docs/MTLS_DEPLOYMENT_GUIDE.md) — hướng dẫn dành cho DevOps để dựng step-ca, cấu hình OIDC provisioner và vòng đời chứng chỉ
- [Triển khai đám mây](../docs/runtime/quickstart.md) — hướng dẫn chi tiết `bindu deploy`
- [Gateway](../docs/GATEWAY.md) — điều phối đa agent
- [Private skills](../docs/PRIVATE_SKILLS.md) — ẩn danh mục thương mại khỏi public catalog; chỉ hiển thị cho các DID đối tác trong allowlist
- [Kiến trúc gRPC](../docs/grpc/) — dành cho bất kỳ ai muốn xây dựng SDK cho một ngôn ngữ mới
- [Các lỗi đã biết](../bugs/known-issues.md) — hãy đọc kỹ trước khi đưa lên production
- [Xử lý sự cố](../docs/AUTHENTICATION.md#troubleshooting) — các lỗi bạn có thể gặp và cách khắc phục

<br/>

## Kiểm thử

```bash
uv run pytest tests/unit/ -v                                    # unit tests nhanh
uv run pytest tests/integration/grpc/ -v -m e2e                 # kiểm thử gRPC E2E
uv run pytest -n auto --cov=bindu --cov-report=term-missing     # toàn bộ bộ test
```

<br/>

## Đóng góp

```bash
git clone https://github.com/getbindu/Bindu.git
cd Bindu
uv venv --python 3.12.9 && source .venv/bin/activate
uv sync --dev
pre-commit run --all-files
```

Hướng dẫn đầy đủ nằm trong [`.github/contributing.md`](../.github/contributing.md). Phần lớn trao đổi hằng ngày diễn ra trên [Discord](https://discord.gg/3w5zuYUuwt) — hãy ghé qua chào hỏi nhé.

<br/>

## Nhóm bảo trì (Maintainers)

<table>
  <tr>
    <td align="center">
      <a href="https://github.com/raahulrahl">
        <img src="https://github.com/raahulrahl.png?size=120" width="100" alt="Raahul Dutta" /><br />
        <sub><b>Raahul Dutta</b></sub>
      </a>
    </td>
    <td align="center">
      <a href="https://github.com/Paraschamoli">
        <img src="https://github.com/Paraschamoli.png?size=120" width="100" alt="Paras Chamoli" /><br />
        <sub><b>Paras Chamoli</b></sub>
      </a>
    </td>
    <td align="center">
      <a href="https://github.com/chandan-1427">
        <img src="https://github.com/chandan-1427.png?size=120" width="100" alt="Chandan" /><br />
        <sub><b>Chandan</b></sub>
      </a>
    </td>
  </tr>
</table>

<br/>

## Ghi nhận đóng góp

Bindu được xây dựng trên nền tảng của rất nhiều dự án mã nguồn mở tuyệt vời:

[FastA2A](https://github.com/pydantic/fasta2a) · [A2A](https://github.com/a2aproject/A2A) · [x402](https://github.com/coinbase/x402) · [Hugging Face chat-ui](https://github.com/huggingface/chat-ui) · [12 Factor Agents](https://github.com/humanlayer/12-factor-agents) · [OpenCode](https://github.com/anomalyco/opencode) · [OpenMoji](https://openmoji.org/) · [ASCII Space Art](https://www.asciiart.eu/space/other)

<br/>

## Lịch sử sao (Star history)

<a href="https://star-history.com/#getbindu/Bindu&Date">
  <img src="https://api.star-history.com/svg?repos=getbindu/Bindu&type=Date" alt="Star history">
</a>

<br/>

## Giấy phép

Apache 2.0. Xem [LICENSE.md](../LICENSE.md).

<p align="center">
  <em>"Chúng tôi tin vào thuyết hoa hướng dương — cùng nhau vươn cao, mang lại hy vọng và ánh sáng cho Internet of Agents."</em>
</p>

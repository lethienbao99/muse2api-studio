<h1 align="center">muse2api</h1>

<p align="center">
  <b>Tiếng Việt</b> | <a href="README.en.md">English</a> | <a href="README.zh-CN.md">中文</a>
</p>

<p align="center">
  Dùng tài khoản <a href="https://muse.ai">muse.ai</a> như một <b>API kiểu OpenAI</b>, kèm bộ công cụ làm phim, tạo ảnh hàng loạt và tạo video ngay trên dashboard.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-blue?logo=python" alt="Python" />
  <img src="https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi" alt="FastAPI" />
  <img src="https://img.shields.io/badge/API-OpenAI%20Compatible-green" alt="OpenAI Compatible" />
  <img src="https://img.shields.io/badge/License-MIT-lightgrey" alt="License" />
</p>

---

## Mục lục

- [muse2api làm được gì](#muse2api-làm-được-gì)
- [Cần chuẩn bị](#cần-chuẩn-bị)
- [Cài đặt](#cài-đặt)
- [Chạy server](#chạy-server)
- [Nạp tài khoản muse.ai](#nạp-tài-khoản-museai)
- [Dùng dashboard](#dùng-dashboard)
  - [Làm phim](#làm-phim)
  - [Ảnh hàng loạt](#ảnh-hàng-loạt)
  - [Tạo video](#tạo-video)
- [Dùng như API OpenAI](#dùng-như-api-openai)
- [Dùng như API Anthropic (Claude Code)](#dùng-như-api-anthropic-claude-code)
- [Chạy bằng Docker](#chạy-bằng-docker)
- [Cấu hình hay dùng](#cấu-hình-hay-dùng)
- [Hạn mức (quota) và nhiều tài khoản](#hạn-mức-quota-và-nhiều-tài-khoản)
- [Kho proxy](#kho-proxy)
- [Xử lý sự cố](#xử-lý-sự-cố)
- [Phát triển](#phát-triển)
- [Ghi nhận và giấy phép](#ghi-nhận-và-giấy-phép)

## muse2api làm được gì

muse2api là một server chạy trên máy bạn. Nó đăng nhập muse.ai bằng cookie của tài khoản bạn, điều khiển giao diện web muse.ai qua Chrome chạy ẩn, rồi mở ra:

- **API tương thích OpenAI**: `/v1/chat/completions`, `/v1/responses`, `/v1/images/generations`, `/v1/images/edits`, `/v1/videos`, `/v1/models`. Mọi công cụ hỗ trợ OpenAI và cho đổi `base_url` đều dùng được: SDK OpenAI, Aider, Continue, Cline, LobeChat, Cherry Studio…
- **API kiểu Anthropic**: `/v1/messages`, cho các công cụ chỉ hỗ trợ Claude như Claude Code và SDK Anthropic.
- **Dashboard** tại `/dashboard`:
  - Quản lý tài khoản, API key, xem log request và quota.
  - **Tìm ý tưởng**: xem đề tài đang được xem nhiều ở Việt Nam, Trung Quốc và quốc tế, AI đổi thành ý tưởng phim mới, chấm độ đông người làm bằng số liệu YouTube.
  - **Làm phim**: nhập một ý tưởng, tool tự viết kịch bản, tạo ảnh, video, lồng tiếng, chèn nhạc rồi dựng thành MP4, kèm gói để chỉnh tiếp trong CapCut.
  - **Ảnh hàng loạt**: dán một yêu cầu dài hoặc nhập file `.txt`/`.md`, AI tách thành nhiều ảnh, tải về đúng tên file bạn yêu cầu.
  - **Tạo video**: tạo video theo đúng prompt, có thể kèm ảnh làm khung hình đầu hoặc ảnh tham chiếu nhân vật, sản phẩm, phong cách.
- **Nhiều tài khoản**: tự chia tải, tự chuyển sang tài khoản khác khi lỗi. Hết lượt video thì chỉ chặn video trên tài khoản đó, chat và ảnh vẫn chạy.

> [!WARNING]
> Đây không phải API chính thức của muse.ai. Công cụ dùng cookie đăng nhập web, có thể vi phạm điều khoản của muse.ai và có thể ngừng chạy khi muse.ai đổi giao diện. Nên dùng tài khoản phụ. **Không bao giờ chia sẻ cookie, file `.env` hay thư mục `data/`**: chúng cho phép dùng toàn quyền tài khoản của bạn.

![Ảnh hàng loạt](docs/images/dashboard-batches.png)

## Cần chuẩn bị

| Thứ | Ghi chú |
|---|---|
| Python **3.10 trở lên** | Đã chạy với 3.12 trên Windows 11. |
| **Google Chrome** hoặc Chromium | Server tự mở một Chrome chạy ẩn, dùng profile riêng, không đụng tới Chrome bạn đang dùng. |
| Tài khoản **muse.ai** | Đăng nhập trên Chrome để lấy cookie. |
| Khoảng 2 GB RAM trống | Mỗi luồng song song của một tài khoản là một tab Chrome, khoảng 300 MB. |
| Khoảng 2 GB ổ đĩa nếu dùng Làm phim | Gói lồng tiếng VieNeu-TTS và model giọng đọc khá nặng. |

ffmpeg (dùng để dựng phim) **không cần cài riêng**: gói `film` đã kèm sẵn một bản ffmpeg.

## Cài đặt

**Windows (PowerShell)**

```powershell
git clone https://github.com/lethienbao99/muse2api-studio.git
cd muse2api-studio
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[film]"
Copy-Item .env.example .env
```

**macOS / Linux**

```bash
git clone https://github.com/lethienbao99/muse2api-studio.git
cd muse2api-studio
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[film]"
cp .env.example .env
```

Không cần trang Làm phim thì cài `pip install -e .` cho nhẹ (bỏ VieNeu-TTS). Ảnh hàng loạt và Tạo video vẫn chạy bình thường.

> Nếu PowerShell báo không cho chạy `Activate.ps1`, chạy một lần `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, hoặc bỏ qua bước kích hoạt và gọi thẳng `.\.venv\Scripts\python.exe`.

### Sửa file `.env`

Mở `.env` và sửa mấy dòng sau để dùng muse.ai thật (mặc định là `mock`, chỉ trả dữ liệu giả):

```ini
MUSE2API_DRIVER=browser

# Windows: bắt buộc khai báo, server không tự tìm Chrome trên Windows
MUSE2API_CHROMIUM_PATH=C:\Program Files\Google\Chrome\Application\chrome.exe
# Windows: nên dùng đường dẫn TUYỆT ĐỐI, đường dẫn tương đối có thể làm Chrome báo "profile in use"
MUSE2API_BROWSER_PROFILE_DIR=D:\duong-dan\muse2api\data\browser-profile
```

Trên macOS/Linux, server tự tìm Chrome/Chromium ở các vị trí thường gặp. Chỉ cần khai báo `MUSE2API_CHROMIUM_PATH` khi nó không tìm thấy.

## Chạy server

```powershell
.\.venv\Scripts\python.exe -m muse2api      # macOS/Linux: python -m muse2api
```

Thấy dòng `muse2api 0.6.0 ready (driver=browser)` là xong. Server nghe ở `http://127.0.0.1:18610`. Tắt bằng `Ctrl+C`.

**Key truy cập:** nếu `.env` để trống `MUSE2API_API_KEY`, lần chạy đầu server tự tạo key và lưu ở `data/api_key`. Key này dùng cho cả API (`/v1/*`) lẫn dashboard và các route quản trị (`/admin/*`). Muốn tách riêng thì đặt `MUSE2API_ADMIN_KEY`.

```powershell
Get-Content data\api_key      # macOS/Linux: cat data/api_key
```

Mở **http://127.0.0.1:18610/dashboard** và dán key vào là vào được dashboard.

## Nạp tài khoản muse.ai

Cookie đăng nhập muse.ai là cookie `httpOnly`, script trên trang không đọc được, nên repo kèm sẵn một extension Chrome để lấy và gửi chúng lên server.

1. Trên dashboard, vào **Accounts** → bấm **Download extension**, rồi giải nén file zip. Extension cũng nằm sẵn trong thư mục [src/muse2api/web/extension](src/muse2api/web/extension).
2. Mở `chrome://extensions`, bật **Developer mode**, bấm **Load unpacked** và chọn thư mục vừa giải nén.
3. Đăng nhập https://muse.ai trên Chrome đó, tới khi thấy giao diện chat.
4. Bấm icon extension, điền:
   - **Gateway URL**: `http://127.0.0.1:18610`
   - **Admin Key**: nội dung `data/api_key`
   - **Account label**: tên tuỳ ý để nhận ra tài khoản
5. Bấm **Read and import**. Chrome hỏi quyền truy cập `127.0.0.1` thì chọn **Allow**. Popup báo *Imported successfully* là xong.

Muốn thêm tài khoản khác: đăng xuất muse.ai, đăng nhập tài khoản mới, rồi import lại với label khác. Trên trang Accounts còn có nút **Bulk import**, nhận mỗi dòng một `label | chuỗi cookie`.

> Phiên đăng nhập muse.ai hết hạn **30 ngày** sau lần đăng nhập, server không gia hạn được. Thẻ tài khoản trên dashboard ghi còn bao nhiêu ngày; gần hết hạn thì đăng nhập lại muse.ai và import lại.

## Dùng dashboard

| Trang | Dùng để |
|---|---|
| **Overview** | Số request, tỉ lệ lỗi, độ trễ. |
| **Accounts** | Bật/tắt, gia hạn phiên, **Reset**, xem quota và ngày hết hạn cookie của từng tài khoản. |
| **Proxy** | Kho proxy, gán IP riêng cho từng tài khoản (xem [Kho proxy](#kho-proxy)). |
| **API Keys** | Tạo key riêng cho từng người/ứng dụng (dạng `m2a-…`, chỉ hiện một lần), thu hồi khi cần. |
| **Requests** | Log từng request: key nào, tài khoản nào, model, trạng thái, thời gian. |
| **Tìm ý tưởng** · **Làm phim** · **Ảnh hàng loạt** · **Tạo video** | Bốn công cụ sáng tạo bên dưới. |

Những trang đang chạy việc tự cập nhật mỗi 3 giây. Có thể tắt trình duyệt, việc vẫn chạy trên server. Server khởi động lại giữa chừng thì việc dở được đánh dấu *Gián đoạn*, bấm **Chạy tiếp** để làm nốt phần còn thiếu mà không tốn lại quota cho phần đã xong.

### Tìm ý tưởng

Nhập một chủ đề (hoặc để trống), chọn nơi để tìm (**Việt Nam**, **Trung Quốc**, **Quốc tế**), chọn làm phim cho ai xem, rồi bấm **Tìm ý tưởng**. Khoảng 1–2 phút sau có chừng 10 ý tưởng, mỗi ý có lý do, nguồn kèm số liệu và nút **Làm phim từ ý này** để mở form phim mới đã điền sẵn. Việc này chỉ tốn lượt chat, không tốn lượt video.

- **Nguồn**: Google Trends và gợi ý tìm kiếm YouTube (Việt Nam); Bilibili, Baidu, Douyin, Weibo (Trung Quốc); Webtoon, Google Trends Mỹ và gợi ý YouTube tiếng Anh (quốc tế); và Muse tự tìm trên web, trong đó **TikTok** là một nguồn riêng (TikTok không cho đọc thẳng nên Muse đọc các trang theo dõi trend TikTok). Số liệu và link lấy thẳng từ nguồn, trừ dòng có nhãn *AI đọc, chưa kiểm chứng*. Trừ Google Trends, đây là các đường không chính thức nên có thể hỏng; nguồn nào hỏng thì bỏ qua, các nguồn khác vẫn chạy. Kết quả mỗi nguồn được giữ 3 giờ.
- **Lọc kết quả**: bấm tên nền tảng để chỉ xem ý tưởng rút ra từ đó, hoặc *Có số liệu thật* để chỉ xem ý có con số lấy thẳng từ nguồn.
- **Làm phim cho ai xem**: chọn *Quốc tế* thì ý tưởng ưu tiên kể bằng hình, ít thoại, từ khoá và độ đông được xét theo YouTube tiếng Anh, và form phim mới chọn sẵn lời thoại tiếng Anh, chỉ phụ đề.
- **Độ đông người làm**: mặc định có nhãn *AI đoán* (chỗ nào AI tự suy ra đều có nhãn này). Muốn đo thật, tạo key miễn phí: vào [console.cloud.google.com](https://console.cloud.google.com), tạo dự án, bật **YouTube Data API v3**, tạo **API key**, thêm `MUSE2API_YOUTUBE_API_KEY=...` vào `.env` rồi khởi động lại server. Mỗi lần tìm dùng khoảng 20 trong 100 lượt tìm YouTube miễn phí mỗi ngày.
- **Điểm 0–100**: tối đa 40 điểm cho số video trên 100.000 lượt xem trong 90 ngày, 40 điểm cho số kênh dưới 10.000 người theo dõi có video bùng lên, 20 điểm khi ít video mới mỗi tuần. Điểm chỉ phản ánh YouTube và không bảo đảm video sẽ lên xu hướng.
- Tool chỉ mượn đề tài và kiểu kể. Đừng tải lại, dịch lại hay chép kịch bản của video gốc.

### Làm phim

Trong **Phim mới**, chọn **Kịch bản có sẵn** nếu bạn đã có nội dung. Dán văn bản hoặc mở tệp `.txt` UTF-8, chọn thời lượng rồi bấm **Phân tích kịch bản**. Muse nhận văn bản và đề xuất cách chia cảnh, nhân vật, góc máy và lời thoại. Mỗi phim nhận tối đa 20.000 ký tự và 24 cảnh quay. Nên tách riêng từng đoạn hành động và từng câu thoại thành các dòng, ghi rõ tên người nói.

Mở **Đoạn gốc** dưới mỗi cảnh quay để đối chiếu với kịch bản. Số dòng được tính từ 1, bỏ qua dòng trống. Bạn có thể sửa trực tiếp hoặc nhập góp ý rồi bấm **Chia lại cảnh**. Hệ thống chờ duyệt trước khi tự tạo ảnh và video. Nếu phân tích thất bại, hệ thống giữ bản gốc để bạn thử lại.

Nếu chỉ có tiêu đề, chọn **Từ ý tưởng**. Quy trình diễn ra như sau.

1. **Kịch bản**: AI viết nhân vật, các cảnh, các shot (cỡ cảnh, chuyển động máy, thời lượng, lời thoại, kiểu chuyển cảnh) theo cấu trúc mở – phát triển – cao trào – kết. Tool vẽ luôn ảnh nhân vật rồi **dừng lại chờ bạn duyệt** (xem bên dưới).
2. **Ảnh tham chiếu**: mỗi nhân vật và mỗi bối cảnh một ảnh, để các shot giữ đúng mặt người và nơi chốn.
3. **Khung hình** cho từng shot, rồi **video** từ khung hình đó. Shot nào tạo video lỗi hoặc hết lượt thì dùng ảnh chuyển động chậm (Ken Burns) thay thế, phim vẫn hoàn thành.
4. **Lồng tiếng** tiếng Việt bằng [VieNeu-TTS](https://github.com/pnnbao97/VieNeu-TTS), tự chọn giọng theo giới tính và vùng miền của nhân vật. Có thể đổi giọng từng nhân vật. Hoặc để **Muse tự nói, khớp miệng** (thử nghiệm, xem bên dưới).
5. **Nhạc nền**: Muse tự viết một bài theo không khí và độ dài phim, hoặc chọn từ thư mục `data/music`.
6. **Dựng phim** bằng ffmpeg: các shot nối bằng **chuyển mềm** (hoặc hoà tan, mờ qua đen, cắt thẳng; đổi được ở từng shot), phụ đề tiếng Việt (font Be Vietnam Pro, kèm sẵn theo giấy phép OFL; câu dài tự tách thành từng cụm), nhạc tự nhỏ lại khi có thoại. **Tiếng gốc của từng video** (sóng, mưa, bước chân) được giữ nhỏ bên dưới; tắt hoặc bật lại bằng **Đổi âm thanh**, không tốn lượt video.

Kết quả: **MP4 đăng được ngay** và **gói CapCut** (clip từng shot, giọng đọc `.wav`, tiếng gốc, nhạc, phụ đề `.srt`, thứ tự dựng `edl.csv`). Có thể làm lại từng shot rồi ghép khi đã ưng ý.

1. Sửa prompt hoặc lời thoại trên thẻ shot. Bấm **Sinh lại video** để giữ ảnh đầu, **Sinh lại từ ảnh mới** để đổi khung hình đầu hoặc **Đọc lại thoại** cho giọng VieNeu. Chỉ shot này được xử lý. Nếu thất bại, clip cũ vẫn còn.
2. Xem trước shot có nhãn **Chưa ghép**. Bản MP4 hiện tại vẫn giữ nguyên. Có thể làm lại nhiều shot trước khi ghép.
   Để dùng clip từ máy, bấm **Thay video từ máy tính** trên thẻ shot. Chọn video dài 2–30 giây và nguồn âm thanh. Bạn có thể giữ tiếng của clip, dùng tiếng từ tệp khác hoặc tắt tiếng. Nếu đã lưu nhạc riêng cho shot trong `data/films/<film_id>/sources/shot_05.m4a` (ví dụ shot 5), dashboard sẽ chọn sẵn nhạc đó. Mỗi tệp tối đa 250 MB. Clip nhập dùng thời lượng mới và âm thanh đã chọn, không chèn lời đọc, phụ đề hay nhạc nền chung vào đoạn này.

3. Tích những shot muốn đưa vào phim, kể cả các shot cũ. Bấm **Ghép lại phim** và kiểm tra danh sách. FFmpeg ghép theo thứ tự kịch bản, giữ nhạc hiện có và cập nhật gói CapCut. Thao tác này không gửi yêu cầu tới Muse. Nếu thiếu tư liệu, sinh riêng shot đó hoặc bỏ tích trước khi ghép.

**Duyệt trước khi tạo video** (bật sẵn trong form, bỏ chọn thì phim chạy thẳng tới cuối): khi phim ở trạng thái **Chờ duyệt**, chưa có khung hình hay video nào được tạo nên chưa tốn lượt video. Bạn có thể:

- sửa tên, tuổi, ngoại hình, giọng của nhân vật rồi bấm **Vẽ lại ảnh**;
- bấm **Vẽ theo ảnh…** để tải ảnh của bạn lên và vẽ nhân vật theo ảnh đó: lấy cả người và trang phục, hoặc chỉ khuôn mặt (trang phục theo mô tả). Ảnh mẫu được giữ lại cho những lần vẽ sau. Nút này cũng có ở nhân vật cố định của bộ phim;
- sửa lời thoại, prompt, thời lượng, hoặc xoá shot;
- tích **Dùng ảnh chuyển động** ở shot không cần chuyển động thật: tool chỉ tạo khung hình rồi cho máy quay lia chậm trên đó, không tốn lượt video. Sau khi phim xong vẫn bật/tắt được; video đã có được giữ lại nên bật lại không tốn thêm;
- bỏ tích **Tạo shot này** ở những shot chưa muốn làm: tool không tạo ảnh hay video cho chúng và dựng phim từ các shot còn lại. Tiện để làm thử một hai shot trước. Ưng thì tích thêm shot rồi bấm **Sinh tiếp** (hoặc **Sinh shot này** ngay trên thẻ shot), shot đã xong không tạo lại. Nút **Tích / bỏ cả cảnh** chọn nhanh theo cảnh;
- thêm câu thoại cho từng nhân vật và chọn giây bắt đầu nói (**+ Câu thoại**);
- ghi góp ý (*"thêm một shot gọi điện cho con, kết vui hơn"*), hoặc đổi **nhịp phim / độ dài**, rồi bấm **Viết lại**, bao nhiêu lần cũng được;
- ưng thì bấm **Duyệt & tạo video**.

**Bộ phim nhiều tập:** bấm **Bộ phim mới**, ghi tên và nội dung chung, rồi **Tập mới** cho từng tập. Các tập trong bộ:

- dùng chung khung hình và phong cách;
- giữ nguyên **nhân vật cố định**: cùng ngoại hình, ảnh và giọng, không tốn thêm ảnh. Nhân vật mới của một tập tự thêm vào bộ khi tập đó làm video; bạn cũng có thể tự thêm hoặc sửa ở trang của bộ;
- nối tiếp câu chuyện: AI đọc tóm tắt tối đa 10 tập trước rồi mới viết tập mới.

Phim đã làm riêng lẻ cũng đưa vào bộ được: **Sửa thông tin → Thuộc bộ phim**. Xoá bộ phim không xoá các tập, chúng thành phim lẻ.

**Muse tự nói, khớp miệng** (thử nghiệm, chọn ở ô Lồng tiếng, đổi được khi duyệt kịch bản): nhân vật nói ngay trong video nên miệng khớp lời, còn lời dẫn chuyện vẫn dùng VieNeu. Muse tạo giọng mới cho mỗi video, nên tool giữ giọng bằng ba cách:

- mô tả giọng của nhân vật (sửa được khi duyệt) lặp lại y nguyên trong mọi video;
- video đầu tiên nhân vật nói một mình được tạo trước để lấy **giọng mẫu**, gửi kèm các video sau (muse.ai có thể bỏ qua; nếu từ chối thì tool tự gửi lại không kèm giọng mẫu);
- khi dựng, cao độ giọng từng video được kéo về giọng mẫu, miệng vẫn khớp. Lệch quá 25% thì tool không chỉnh mà báo trên shot đó.

Bước này chỉnh độ trầm bổng, không đổi được chất giọng. Kịch bản kiểu này để mỗi video một người nói. Sửa lời thoại sau khi quay thì phải bấm **Sinh lại video**, tốn lượt. Phụ đề có thể lệch lời nói một chút. Shot nào không tạo được video thì câu thoại do VieNeu đọc.

**Nhạc nền Muse tự sinh** (mặc định trong form): muse.ai không có AI làm nhạc riêng, nó viết và tổng hợp bài nhạc bằng mã nên âm thanh khá đơn giản. Việc này thêm khoảng 1–2 phút, không dùng lượt video, và được giao trước cho các tài khoản đã hết lượt video. Muse không làm được thì tool dùng bài trong thư mục nhạc và ghi cảnh báo. Chưa ưng thì bấm **Đổi âm thanh** cạnh nút tải phim.

**Nhạc của bạn:** bỏ file nhạc bản quyền tự do (`mp3`, `wav`, `m4a`, `ogg`, `flac`) vào `data/music`. Đặt tên có từ chỉ không khí, ví dụ `sad_piano.mp3`, `epic_trailer.mp3`, hoặc thêm file `.txt` cùng tên ghi tag (`buồn, piano, sâu lắng`) để tool chọn đúng bài. Thư mục trống và Muse cũng không làm được thì phim không có nhạc.

**Độ dài mỗi video:** muse.ai làm được 4–30 giây một video. Trong form có hai kiểu nhịp phim:

- **Linh hoạt theo kịch bản** (mặc định): bạn chọn tổng độ dài phim, AI tự chia. Cảnh dồn dập, chuyển nơi liên tục thì video ngắn 4–7 giây hoặc nhiều nhịp 1–3 giây trong một video; cảnh trò chuyện, cảm xúc thì dài tới 30 giây.
- **Các video dài bằng nhau**: bạn tự chọn số video và số giây mỗi video.

Video dài được viết theo từng nhịp (*"0-6s: toàn cảnh…; 6-13s: …"*) để một video có nhiều góc máy, hành động và câu thoại, thay vì kéo dài một cảnh, nên phim ít chỗ nối hơn nên liền mạch hơn.

**Chi phí:** muse.ai tính lượt gần theo **số giây**, không theo số video. Đo trên tài khoản miễn phí: video 30 giây tốn khoảng 16% hạn mức tuần, video 5 giây khoảng 3–4%. Mỗi video thêm 1 ảnh khung đầu, mỗi nhân vật/bối cảnh thêm 1 ảnh. Một video 30 giây mất khoảng 4 phút. Lần lồng tiếng đầu tiên chậm hơn vì phải tải và nạp model giọng đọc.

### Ảnh hàng loạt

1. Bấm **Lô ảnh mới**. Dán yêu cầu, hoặc bấm chọn file `.txt`/`.md` (chọn được nhiều file).
2. Kích cỡ ảnh lấy theo prompt (ví dụ “khổ dọc 9:16”, “banner ngang”); không ghi thì muse.ai tự chọn. Chọn số mục tối đa, phong cách chung (không bắt buộc), ảnh tham chiếu chung (không bắt buộc).
3. Chọn cách đọc nội dung:
   - **AI phân tích** (mặc định): hiểu yêu cầu tự do như *"tạo 12 ảnh quảng cáo cho quán cà phê Mộc ở Đà Lạt…"*, tự nghĩ ra từng ảnh và viết prompt chi tiết. Nếu bạn dán sẵn danh sách thì mỗi mục thành một ảnh, giữ đúng thứ tự.
   - **Mỗi gạch đầu dòng / tiêu đề / đoạn là 1 ảnh**: không qua AI, giữ nguyên chữ của bạn.
4. Màn **kiểm tra**: sửa prompt, tên file, khung hình từng mục, bỏ mục không cần, chọn số ảnh mỗi mục (1–4), thêm ảnh tham chiếu riêng cho từng mục. Bấm **Tạo ảnh**.
5. Ảnh tạo song song (mặc định 3 ảnh cùng lúc). Mỗi ảnh có nút **Ảnh mới** (tạo thêm bản khác), **Tải**, **Xoá**. Bấm **Tải ZIP** để lấy cả lô, kèm `prompts.csv` và nội dung gốc.

**Đặt tên file theo yêu cầu.** Nếu nội dung có yêu cầu đặt tên, ảnh tải về mang **đúng tên đó**, kể cả dấu tiếng Việt và dấu cách. Các cách viết đều nhận ra:

```text
1. Logo quán cà phê tối giản màu nâu, đặt tên là logo-main.png
2. Banner trang chủ buổi sáng (tên file: banner_home)
3. Ly latte trên bàn gỗ, lưu thành `latte 01.jpg`
4. Mặt tiền quán buổi tối sp_04.webp
## hero-section.png
Cô gái cầm ly cà phê bên cửa sổ, nắng sớm
```

- Tên có đuôi `.png`/`.jpg`/`.webp` mà muse.ai trả định dạng khác thì ảnh được **đổi sang đúng định dạng** đó.
- Một mục có nhiều ảnh: ảnh đầu giữ đúng tên, các ảnh sau thêm `_2`, `_3`. Hai mục trùng tên cũng được thêm hậu tố để không đè nhau.
- Mục không có tên thì đặt kiểu `001_tieu-de.webp`. Đổi tên sau được, ngay trên thẻ ảnh.

### Tạo video

1. Bấm **Video mới**, nhập prompt hoặc nhập file `.txt`/`.md`.
2. Chọn cách đọc nội dung:
   - **1 video theo đúng prompt** (mặc định): giữ nguyên từng chữ bạn viết.
   - **Mỗi gạch đầu dòng / tiêu đề / đoạn là 1 video**.
   - **AI phân tích**: tách thành nhiều video và viết prompt chuyển động, góc máy.
3. Chọn khung hình (16:9, 9:16, 1:1) và thời lượng (2–30 giây; muse.ai có thể làm tròn).
4. **Tệp tham chiếu** (tối đa 4), chọn một trong bốn cách dùng:
   - **Làm khung hình đầu**: video bắt đầu từ đúng ảnh đó rồi chuyển động. Hợp để "cho ảnh chuyển động", ví dụ ảnh sản phẩm xoay chậm.
   - **Tham chiếu nhân vật / sản phẩm / phong cách**: video mới nhưng giữ cùng nhân vật, sản phẩm, màu sắc với ảnh.
   - **Sửa video tham chiếu**: giữ chuyển động và nhịp của video bạn đưa vào, đổi nội dung theo prompt.
   - **Quay tiếp video tham chiếu**: đoạn mới nối tiếp từ khung cuối của video bạn đưa vào.

   Tệp tham chiếu có thể là ảnh (≤ 12 MB), video MP4/WEBM/MOV hoặc âm thanh MP3/WAV/M4A (≤ 40 MB). Trong prompt gọi tên tệp bằng `@Video1`, `@Image1`, `@Audio1`. Video đã tạo có sẵn nút **Quay tiếp** và **Sửa video**.

**Thay nhân vật trong video:** bấm **Thay nhân vật trong video**, chọn video gốc và đoạn cần lấy (4–30 giây), rồi chọn ảnh nhân vật (tối đa 2, ghi rõ mỗi người thay cho ai) và/hoặc ảnh khung cảnh. Muse giữ động tác, nét mặt, góc máy và nhịp của video gốc, chỉ thay người và nơi chốn. Tool tự cắt và đổi video về đúng định dạng Muse nhận (24 hình/giây, 720p), và ghép lại tiếng gốc nếu bạn chọn giữ. Ảnh nhân vật nên thấy rõ mặt và cả người, nền trơn. Prompt nằm trên thẻ video, sửa rồi bấm **Video mới** để làm lại. Chỉ dùng video và hình người thật khi bạn có quyền và họ đồng ý.

Mục **Video tạo qua API** ở đầu danh sách gom các video do công cụ khác tạo qua `/v1/videos` hoặc trong chat, kèm prompt, lỗi (nếu có) và nút tải. Các file này tự dọn sau số ngày trong `MUSE2API_MEDIA_RETENTION_DAYS` (mặc định 14).
5. Màn kiểm tra, tạo, tải từng video hoặc ZIP, đặt tên file giống hệt [Ảnh hàng loạt](#ảnh-hàng-loạt) (ví dụ *"đặt tên là cafe-sua-da.mp4"*).

Mỗi video thường mất vài phút. Video bị giới hạn theo **tuần** trên muse.ai, xem [Hạn mức](#hạn-mức-quota-và-nhiều-tài-khoản).

## Dùng như API OpenAI

Mọi route `/v1/*` cần header `Authorization: Bearer <key>`. Tên model thật là `muse-chat`, `muse-image`, `muse-video`. Các tên quen thuộc như `gpt-4o`, `dall-e-3`, `gpt-image-1` cũng nhận, nhưng đều chạy model của muse.ai (Muse Spark), không phải GPT.

**Chat (PowerShell)**

```powershell
$KEY = (Get-Content data\api_key -Raw).Trim()
$body = '{"model":"muse-chat","messages":[{"role":"user","content":"Xin chào"}]}'
Invoke-RestMethod http://127.0.0.1:18610/v1/chat/completions -Method Post `
  -Headers @{Authorization = "Bearer $KEY"} -ContentType "application/json" -Body $body
```

**SDK OpenAI cho Python**

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:18610/v1", api_key="<key>")

r = client.chat.completions.create(model="muse-chat",
                                   messages=[{"role": "user", "content": "Viết một bài thơ ngắn về mùa thu"}])
print(r.choices[0].message.content)

img = client.images.generate(model="muse-image", prompt="Phố cổ Hội An về đêm, đèn lồng", size="16:9")
print(img.data[0].url)
```

**Tạo ảnh / video bằng curl (macOS/Linux, Git Bash)**

```bash
KEY=$(cat data/api_key)
# Ảnh
curl http://127.0.0.1:18610/v1/images/generations -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" -d '{"prompt":"Ly cà phê sữa đá trên bàn gỗ","size":"1:1"}'
# Video: trả về task, hỏi lại tới khi status = succeeded rồi lấy result.url
curl http://127.0.0.1:18610/v1/videos -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" -d '{"prompt":"Lá phong rơi trong gió nhẹ","duration":5,"size":"16:9"}'
curl http://127.0.0.1:18610/v1/videos/task_xxx -H "Authorization: Bearer $KEY"
```

`/v1/videos` nhận thêm `"image": "<data URL hoặc http(s) URL>"` để làm khung hình đầu, `"reference_images"`, `"videos"`, `"audios"` (danh sách data URL hoặc URL; `videos` nhận cả link `/v1/media/…` do server này tạo) và `"video_mode": "extend"` (quay tiếp) hoặc `"edit"` (sửa) đi kèm `videos`. Xem đủ các route, tham số và cách gọi trong [README.en.md](README.en.md#api-examples).

**Dùng với Aider (trợ lý code trong terminal)**

```powershell
$env:OPENAI_API_BASE = "http://127.0.0.1:18610/v1"
$env:OPENAI_API_KEY  = (Get-Content data\api_key -Raw).Trim()
aider --model openai/muse-chat --edit-format whole --no-show-model-warnings --timeout 300
```

Lưu ý: muse.ai không có function calling thật, gateway giả lập bằng cách đưa danh sách tool vào prompt. Các agent phụ thuộc nhiều vào tool (Cline, Roo…) chạy kém ổn định hơn Aider. `temperature`, `max_tokens` bị bỏ qua.

## Dùng như API Anthropic (Claude Code)

Route `/v1/messages` nhận đúng định dạng Messages API của Anthropic, gồm cả stream, ảnh và tool. Key gửi bằng `x-api-key` hoặc `Authorization: Bearer` đều được. **Người trả lời là Muse, không phải Claude**, dù bạn ghi tên model nào.

**Claude Code (PowerShell)**, chỉ có tác dụng trong cửa sổ terminal đang mở:

```powershell
$env:ANTHROPIC_BASE_URL   = "http://127.0.0.1:18610"
$env:ANTHROPIC_AUTH_TOKEN = (Get-Content data\api_key -Raw).Trim()
$env:ANTHROPIC_MODEL      = "muse-chat"
$env:ANTHROPIC_SMALL_FAST_MODEL = "muse-chat"
cd D:\duong-dan\du-an-cua-ban
claude
```

Đóng terminal đó là Claude Code trở lại dùng Claude như thường.

**SDK Anthropic cho Python**

```python
import anthropic

client = anthropic.Anthropic(base_url="http://127.0.0.1:18610", api_key="<key>")
msg = client.messages.create(model="muse-chat", max_tokens=1000,
                             messages=[{"role": "user", "content": "Xin chào"}])
print(msg.content[0].text)
```

Giới hạn:

- Tool được giả lập qua prompt, nên việc dài nhiều bước kém ổn định hơn Claude thật. Hãy xem lại thay đổi trước khi chấp nhận.
- Khi có tool, cả câu trả lời hiện ra một lần thay vì hiện dần.
- Nội dung file mà Claude Code đọc sẽ được gửi lên muse.ai.
- Không đọc được PDF, không có tìm web của Anthropic. `max_tokens`, `temperature`, `thinking` bị bỏ qua, và số token chỉ là ước lượng.

## Chạy bằng Docker

Image đã có sẵn Chromium và ffmpeg. Docker image công khai của dự án gốc (`ghcr.io/www222fff/muse2api`) **không có** ba trang Làm phim, Ảnh hàng loạt, Tạo video, nên hãy build từ repo này:

```bash
cp .env.example .env
# BẮT BUỘC sửa trong .env khi chạy Docker:
#   MUSE2API_HOST=0.0.0.0        (để mặc định 127.0.0.1 thì không vào được từ ngoài container)
#   MUSE2API_DRIVER=browser
#   xoá hoặc để trống MUSE2API_CHROMIUM_PATH và MUSE2API_BROWSER_PROFILE_DIR (image tự đặt)
docker compose build --build-arg EXTRAS="[film]"   # bỏ --build-arg nếu không cần lồng tiếng
docker compose up -d
```

Dữ liệu (tài khoản, key, phim, ảnh) nằm ở thư mục `./data` cạnh `docker-compose.yml`. Xem log bằng `docker compose logs -f`.

## Cấu hình hay dùng

Tất cả nằm trong `.env` (tiền tố `MUSE2API_`). Danh sách đầy đủ có trong [.env.example](.env.example).

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `MUSE2API_DRIVER` | `mock` | `browser` để dùng muse.ai thật; `mock` trả dữ liệu giả để thử. |
| `MUSE2API_HOST` · `MUSE2API_PORT` | `127.0.0.1` · `18610` | Địa chỉ và cổng. Đặt `0.0.0.0` để máy khác trong mạng truy cập. |
| `MUSE2API_API_KEY` · `MUSE2API_ADMIN_KEY` | tự tạo | Key cho `/v1/*` và cho dashboard/`/admin/*`. |
| `MUSE2API_CHROMIUM_PATH` | tự tìm | Đường dẫn Chrome. Windows phải khai báo. |
| `MUSE2API_BROWSER_PROFILE_DIR` | `data/browser-profile` | Profile Chrome của server. Windows nên dùng đường dẫn tuyệt đối. |
| `MUSE2API_ACCOUNT_MAX_CONCURRENCY` | `4` | Số việc chạy song song trên một tài khoản (mỗi việc một tab). |
| `MUSE2API_QUOTA_BLOCK_HOURS` | `24` | Tài khoản hết lượt video được chặn **riêng phần video** tới ngày reset ghi trên muse.ai. Đây là số giờ chặn khi không đọc được ngày đó. |
| `MUSE2API_FILM_MAX_PARALLEL` | `2` | Số ảnh/video một phim tạo cùng lúc. |
| `MUSE2API_BATCH_MAX_PARALLEL` | `0` | Số ảnh/video một lô (Ảnh hàng loạt, Tạo video) tạo cùng lúc. `0` là tự tính theo số ảnh cần tạo và số tài khoản đang sẵn sàng: mỗi tài khoản tối đa 2 ảnh hoặc 1 video, tổng tối đa 10. |
| `MUSE2API_MUSIC_DIR` | `data/music` | Thư mục nhạc nền cho Làm phim. |
| `MUSE2API_YOUTUBE_API_KEY` | trống | Key YouTube Data API v3 để **Tìm ý tưởng** đo độ đông người làm. |
| `MUSE2API_TTS_NARRATOR_VOICE` | `Thiện Minh` | Giọng người dẫn chuyện (VieNeu-TTS). |
| `MUSE2API_MEDIA_RETENTION_DAYS` | `14` | Ảnh/video tạo qua API (`data/media`) tự xoá sau số ngày này; `0` là giữ mãi. Phim và các lô trên dashboard **không** bị xoá tự động. |
| `MUSE2API_PUBLIC_BASE` | trống | URL công khai dùng trong link ảnh/video khi đặt server sau tên miền hoặc proxy. |

Các số `*_MAX_PARALLEL` nên nhỏ hơn hoặc bằng `MUSE2API_ACCOUNT_MAX_CONCURRENCY` nhân số tài khoản.

## Hạn mức (quota) và nhiều tài khoản

- muse.ai giới hạn chat, ảnh và đặc biệt **video theo tuần** cho mỗi tài khoản. Bấm **Quota** trên thẻ tài khoản để xem mức đã dùng và ngày reset.
- **Hết lượt video**: server nhận ra ngay câu báo của muse.ai, chặn **chỉ phần video** trên tài khoản đó tới 0h ngày reset (đọc từ mục Usage của muse.ai). Tới ngày mà vẫn hết lượt thì cứ 3 giờ thử lại một lần; không đọc được ngày thì chặn `MUSE2API_QUOTA_BLOCK_HOURS` giờ. Thẻ tài khoản hiện nhãn *No video*. Chat và ảnh trên tài khoản vẫn chạy. Video tự chuyển sang tài khoản khác còn lượt; hết sạch thì báo lỗi ngay chứ không thử đi thử lại.
- Biết chắc quota đã được làm mới thì bấm **Reset** trên thẻ tài khoản để gỡ chặn sớm.
- **Tài khoản không được tạo video**: có tài khoản bị muse.ai từ chối vì quốc gia/khu vực. Thẻ tài khoản hiện *Không hỗ trợ video ở khu vực này*; video chuyển sang tài khoản khác cho tới khi bạn bấm **Reset**.
- Trong Làm phim, Ảnh hàng loạt, Tạo video: khi hết lượt, các mục còn lại được đánh dấu *Bỏ qua*. Có lượt trở lại thì bấm **Chạy tiếp**.
- **Nhiều tài khoản** giúp chạy nhanh hơn và bền hơn: server tự chia việc và tự chuyển tài khoản khi một tài khoản lỗi. Nhiều request cùng lúc trên **một** tài khoản sẽ chậm nhau, vì mỗi tài khoản muse.ai chạy trên một máy ảo.

### Đếm clip và giới hạn video của từng tài khoản

Trang **Accounts** ghi trên mỗi tài khoản: số clip đã tạo tuần này, tổng số clip, số clip 5 giây còn tạo được và giới hạn mỗi tuần.

- muse.ai tính lượt video theo **số giây** và không công bố giới hạn. Ban đầu tool dùng số *Ước tính* (khoảng 140 giây, tức 28 clip 5 giây mỗi tuần, rút từ vài tài khoản miễn phí), trừ đi phần % hạn mức tuần đã dùng.
- Khi một tài khoản bị báo hết lượt trong một tuần được đếm đủ từ đầu, tổng số giây lúc đó thành giới hạn *Đo được* của riêng tài khoản đó.
- Chỉ đếm clip tạo qua tool, không thấy clip bạn tạo tay trên muse.ai. Dữ liệu nằm ở `data/clips.jsonl`.

## Kho proxy

Mặc định mọi tài khoản đi bằng mạng của máy chạy server. Trang **Proxy** cho phép gán cho từng tài khoản một đường ra Internet riêng. Tool không kèm proxy, bạn tự chuẩn bị.

1. **Thêm proxy.**
   - **HTTP / SOCKS5:** bấm **Thêm proxy**, mỗi dòng một proxy: `Tên | socks5://user:matkhau@1.2.3.4:1080`, `http://user:matkhau@host:8080` hoặc `1.2.3.4:8080:user:matkhau`.
   - **WireGuard:** bấm **Thêm WireGuard** rồi chọn file `.conf` tải từ VPN của bạn (Proton, Mullvad…). Mỗi file phải có khoá riêng. Chỉ tài khoản được gán đi qua VPN, máy của bạn vẫn dùng mạng thường.
2. **Kiểm tra.** Server gọi `ipinfo.io` qua proxy và hiện IP đầu ra, quốc gia, độ trễ.
3. **Gán.** Chọn proxy trên thẻ tài khoản ở trang **Accounts**, hoặc bấm **Tự chia cho tài khoản** để mỗi tài khoản chưa có proxy nhận một proxy chưa ai dùng. Mỗi proxy tối đa 5 tài khoản.

Cần biết:

- **Proxy hỏng hoặc bị tắt thì tài khoản báo lỗi**, server chuyển việc sang tài khoản khác, không bao giờ tự quay về mạng của máy.
- Muốn xoá proxy thì phải đổi proxy của các tài khoản đang dùng nó trước.
- Xoá tài khoản rồi import lại thì tài khoản mới chưa có proxy; hãy gán lại.
- Mật khẩu và khoá WireGuard lưu dạng thường trong `data/proxies.json` trên máy bạn; API và dashboard không hiện lại.
- Proxy không bảo đảm mở được video cho tài khoản bị chặn theo khu vực, và đổi IP liên tục có thể khiến muse.ai nghi ngờ tài khoản.

**WireGuard cần chương trình [wireproxy](https://github.com/windtf/wireproxy/releases).** Tải bản cho hệ điều hành của bạn, giải nén và đặt `wireproxy.exe` (Linux/macOS: `wireproxy`) vào `data/bin/`, hoặc khai báo `MUSE2API_WIREPROXY_PATH`. Image Docker đã có sẵn.

## Xử lý sự cố

| Hiện tượng | Cách xử lý |
|---|---|
| Server không lên, log có `RESULT_CODE_PROFILE_IN_USE` hoặc Chrome thoát mã 21 | Đặt `MUSE2API_BROWSER_PROFILE_DIR` là đường dẫn **tuyệt đối**. Kiểm tra không còn Chrome nào của server cũ đang dùng thư mục profile đó. |
| Log báo `Chromium/Chrome not found` | Khai báo `MUSE2API_CHROMIUM_PATH` trỏ tới `chrome.exe` (Windows) hoặc file chạy Chrome/Chromium. |
| Extension báo import xong nhưng dashboard không thấy tài khoản | Kiểm tra Gateway URL đúng `http://127.0.0.1:18610` (không `https`, không `/` thừa), đã chọn **Allow** khi Chrome hỏi quyền, và server đang chạy. |
| Tài khoản báo *session error* | Cookie hết hạn hoặc bị đăng xuất. Đăng nhập lại muse.ai và import lại. |
| Video báo *out of video quota* | Tài khoản hết lượt video tuần. Thêm tài khoản khác, hoặc chờ reset rồi bấm Reset / Chạy tiếp. |
| Làm phim báo thiếu ffmpeg | Cài `pip install -e ".[film]"`, hoặc đặt `MUSE2API_FFMPEG_PATH` trỏ tới ffmpeg có sẵn. |
| Phim chỉ có phụ đề, không có giọng đọc | Chưa cài gói `film`. Lỗi `Tokenizer.encode` thì chạy `pip install "tokenizers<1"`. |
| Không vào được dashboard khi chạy Docker | Đặt `MUSE2API_HOST=0.0.0.0` trong `.env` rồi `docker compose up -d` lại. |
| Muốn xem muse.ai đang làm gì | Đặt `MUSE2API_HEADLESS=false` để Chrome hiện cửa sổ. Đặt `MUSE2API_LOG_LEVEL=DEBUG` để log chi tiết hơn. |

## Phát triển

```bash
pip install -e ".[dev,film]"
pytest           # chạy bằng driver mock, không cần mạng hay tài khoản
ruff check src tests
```

Kiến trúc nằm trong [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Code ba công cụ sáng tạo:

- `src/muse2api/film/`: Làm phim (kịch bản, pipeline, dựng ffmpeg, TTS, nhạc).
- `src/muse2api/batch/`: Ảnh hàng loạt và Tạo video (phân tích brief, chạy lô, đặt tên file).
- `src/muse2api/api/routes/films.py`, `batches.py`: các route cho dashboard.
- `src/muse2api/web/dashboard.html`: toàn bộ giao diện dashboard (một file).

## Ghi nhận và giấy phép

Repo này phát triển tiếp từ [muse2api](https://github.com/www222fff/muse2api) của www222fff và những người đóng góp, thêm các trang Làm phim, Ảnh hàng loạt, Tạo video và một số bản sửa lỗi. Phát hành theo giấy phép [MIT](LICENSE).

Dự án chỉ phục vụ học tập và nghiên cứu kỹ thuật. Hãy tuân thủ điều khoản sử dụng của muse.ai và pháp luật nơi bạn sống.

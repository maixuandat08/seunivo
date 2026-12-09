# Seunivo

Seunivo giám sát trang bị bảo hộ (PPE) qua camera bếp. Ứng dụng phân tích nhiều nguồn RTSP, lưu ảnh cảnh báo để người vận hành đối soát và xuất báo cáo theo camera hoặc ca làm việc.

![Dashboard báo cáo PPE của Seunivo với dữ liệu minh họa](docs/images/dashboard.png)

[Xem màn hình thống kê với dữ liệu minh họa](docs/images/thong-ke.png)

## Luồng chính

1. **Nhận hình và phân tích.** Mỗi camera có phiên xử lý riêng. Khi luồng chậm, hệ thống ưu tiên khung hình mới nhất và kết nối lại nếu RTSP gián đoạn. Có thể đặt quy định PPE theo camera và đối chiếu mẫu đồng phục theo ca.
2. **Ghi sự kiện và đối soát.** Hệ thống tích lũy bằng chứng theo từng lượt người. Người vận hành xem ảnh trong sổ sự kiện và kết luận riêng từng món là có, thiếu hoặc ảnh chưa đủ rõ.
3. **Lập báo cáo.** Dashboard lọc dữ liệu SQLite theo thời gian, camera và phiên. CSV chi tiết chứa cả quan sát lẫn kết luận. CSV vi phạm đã xác minh chỉ lấy các mục có kết luận thiếu.

Hệ thống hỗ trợ áo đồng phục, mũ trùm đầu, khẩu trang, ủng, găng tay, tạp dề, kính bảo hộ, tấm che mặt và bao giày. Dashboard cũng hiển thị FPS, độ trễ và số khung bị thay theo camera.

## Chạy nhanh

Để mở dashboard trống, chạy bằng Python 3.11 từ thư mục dự án. Bước này chưa cần model hoặc camera.

```powershell
python dashboard.py
```

Mở [dashboard cục bộ](http://127.0.0.1:8765). Khi có môi trường suy luận và model, vào **Điều khiển camera → Thêm camera**, nhập tên và URL RTSP của thiết bị, lưu rồi bấm **Bắt đầu**. Đặt các nhóm PPE bắt buộc trong **Cấu hình nhận diện**.

### Suy luận bằng Docker

Đặt bộ model của bản triển khai vào thư mục `models/` trước khi build. Các tệp được dùng bởi Dockerfile gồm:

| Tệp | Vai trò |
| --- | --- |
| `kitchen-yoloe-expanded.pt` | Nhận diện người và các nhóm PPE |
| `kitchen-apron.pt` | Xác minh tạp dề |
| `yolo26n-pose.pt` | Tư thế và vùng cổ tay |
| `garment-prompts.npz` | Đặc trưng nhãn cho vùng áo và tạp dề |
| `glove-yolov8s.pt`, `glove-LICENSE.txt` | Bộ xác minh găng tay và thông tin giấy phép đi kèm |

Trọng số và dữ liệu vận hành được cung cấp riêng theo môi trường triển khai. Docker mặc định công bố dashboard trên loopback và lưu dữ liệu trong `data/`.

```powershell
# CPU
docker compose up -d --build

# NVIDIA CUDA
docker compose -f compose.yaml -f compose.gpu.yaml up -d --build
```

### Thử ảnh hoặc video

Sau khi chuẩn bị model, cài phụ thuộc vào môi trường Python và dùng CLI để kiểm tra tệp cục bộ.

```powershell
python -m pip install -r requirements.txt
python app.py --source "duong-dan/bep.mp4" --no-display
```

## Mã nguồn

| Thành phần | Tệp |
| --- | --- |
| Phân tích ảnh và video | `app.py`, `gloves.py`, `uniforms.py`, `far_tiles.py` |
| Vận hành và đo tải camera | `camera_control.py`, `camera_metrics.py` |
| Dashboard, cấu hình theo bếp và phân quyền | `dashboard.py`, `dashboard/`, `kitchen_profiles.py`, `access_control.py` |
| Sự kiện, đối soát và CSV | `reporting.py` |

Giấy phép mã nguồn được ghi trong [LICENSE](LICENSE).

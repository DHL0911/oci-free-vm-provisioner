# OCI Always Free VM Provisioner

GitHub Actions로 매 20분마다 최대 12분간 **90초(+0~10초 지터) 간격**으로 OCI `VM.Standard.A1.Flex` (`2 OCPU / 12GB` ↔ `1 OCPU / 6GB` 교대) 생성을 자동 시도합니다.

- 모든 OCI 인증 정보·OCID·SSH 공개키·Slack 웹훅은 GitHub Encrypted Secrets에만 보관되며 코드와 로그에 출력되지 않습니다.
- `429 TooManyRequests` 발생 시 지수 백오프(`180초 → 360초 → 최대 900초`)를 적용합니다.
- 기존 VM이 있거나 생성에 성공하면 Slack 완료 알림을 보내고 스케줄 워크플로우를 자동 비활성화합니다.

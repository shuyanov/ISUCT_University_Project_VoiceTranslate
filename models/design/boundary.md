# Проектная диаграмма классов. Фрагмент пользовательского интерфейса
```mermaid
classDiagram
namespace boundary {
class AccessView
class SessionListView
class FilesView
class TranslationConfigView
class ProcessingStatusView
class ResultView
class StatusHandler
}
class ISessionRepository {
<<interface>>
}
class IHistoryRepository {
<<interface>>
}
class Owner
Owner --> AccessView
Owner --> SessionListView
Owner --> FilesView
Owner --> TranslationConfigView
Owner --> ProcessingStatusView
Owner --> ResultView
AccessView --> StatusHandler
SessionListView --> StatusHandler
FilesView --> StatusHandler
TranslationConfigView --> StatusHandler
ProcessingStatusView --> StatusHandler
ResultView --> StatusHandler
StatusHandler --> TranslationController
TranslationController --> Authenticator
TranslationController --> ProcessingService
ProcessingService --> ProcessingSession
ProcessingService --> TranslationConfig
ProcessingService --> VoiceProfile
ProcessingService --> ISessionRepository
ISessionRepository <|.. SqliteSessionRepository
TranslationController --> IHistoryRepository
```
На схеме стрелки от экранов к HTTP-обработчику обозначают обращения через REST. Граничные классы не проверяют бизнес-правила. Это дополнение к серверной модели, полная исходная диаграмма И3 отсутствует.

"""Names and help for the two device-wide, observation-only preferences."""

FIELDS = ("pid_learn_room_closed", "pid_learn_interior_open")

# Closed room | interior door open | shared read-only explanation.
_ROWS = """
en|Learn with room closed|Learn with interior door open|Collect separate PID observations for this condition without changing the active gains. Requires verified room contacts.
el|Εκμάθηση με κλειστό δωμάτιο|Εκμάθηση με ανοιχτή εσωτερική πόρτα|Συλλέγει ξεχωριστές παρατηρήσεις PID για αυτή τη συνθήκη χωρίς να αλλάζει τους ενεργούς συντελεστές. Απαιτούνται επαληθευμένες επαφές του δωματίου.
de|Bei geschlossenem Raum lernen|Bei offener Innentür lernen|Erfasst separate PID-Beobachtungen für diesen Zustand, ohne die aktiven Reglerwerte zu ändern. Verifizierte Raumkontakte sind erforderlich.
ar|التعلّم والغرفة مغلقة|التعلّم مع فتح الباب الداخلي|يجمع ملاحظات PID منفصلة لهذه الحالة دون تغيير معاملات التحكم النشطة. يتطلب حساسات فتح مؤكدة للغرفة.
bg|Обучение при затворена стая|Обучение при отворена вътрешна врата|Събира отделни наблюдения за PID при това условие, без да променя активните коефициенти. Изисква проверени датчици в стаята.
bn|ঘর বন্ধ থাকলে শেখা|ভেতরের দরজা খোলা থাকলে শেখা|সক্রিয় গেইন না বদলে এই অবস্থার জন্য আলাদা PID পর্যবেক্ষণ সংগ্রহ করে। ঘরের যাচাইকৃত কন্টাক্ট সেন্সর প্রয়োজন।
cs|Učit se při uzavřené místnosti|Učit se při otevřených vnitřních dveřích|Shromažďuje samostatná pozorování PID pro tento stav bez změny aktivních parametrů. Vyžaduje ověřené kontakty v místnosti.
da|Lær med lukket rum|Lær med åben indvendig dør|Indsamler særskilte PID-observationer for denne tilstand uden at ændre de aktive forstærkninger. Kræver verificerede kontakter i rummet.
es|Aprender con la habitación cerrada|Aprender con la puerta interior abierta|Recoge observaciones de PID por separado para esta condición sin cambiar las ganancias activas. Requiere sensores de contacto verificados en la habitación.
fa|یادگیری با اتاق بسته|یادگیری با درِ داخلی باز|مشاهدات PID را برای این وضعیت جداگانه ثبت می‌کند، بدون تغییر ضرایب فعال. حسگرهای باز و بستهٔ اتاق باید تأیید شده باشند.
fi|Opi huoneen ollessa suljettu|Opi sisäoven ollessa auki|Kerää erilliset PID-havainnot muuttamatta aktiivisia säätöarvoja. Edellyttää varmennettuja huoneen koskettimia.
fr|Apprendre avec la pièce fermée|Apprendre avec la porte intérieure ouverte|Collecte des observations PID distinctes pour cette situation sans modifier les gains actifs. Nécessite des capteurs d’ouverture vérifiés dans la pièce.
he|למידה כשהחדר סגור|למידה כשהדלת הפנימית פתוחה|אוסף תצפיות PID נפרדות למצב זה בלי לשנות את מקדמי הבקרה הפעילים. נדרשים חיישני פתיחה מאומתים בחדר.
hi|कमरा बंद होने पर सीखें|अंदर का दरवाज़ा खुला होने पर सीखें|सक्रिय गेन बदले बिना इस स्थिति के लिए अलग PID अवलोकन सहेजता है। कमरे के सत्यापित संपर्क सेंसर आवश्यक हैं।
hr|Uči kada je prostorija zatvorena|Uči kada su unutarnja vrata otvorena|Prikuplja odvojena PID opažanja za to stanje bez promjene aktivnih pojačanja. Potrebni su provjereni kontakti u prostoriji.
hu|Tanulás zárt helyiségnél|Tanulás nyitott beltéri ajtónál|Külön PID-megfigyeléseket gyűjt ehhez az állapothoz az aktív erősítések módosítása nélkül. Ellenőrzött helyiségérzékelők szükségesek.
id|Pelajari saat ruangan tertutup|Pelajari saat pintu dalam terbuka|Mengumpulkan pengamatan PID terpisah untuk kondisi ini tanpa mengubah gain aktif. Memerlukan sensor kontak ruangan yang terverifikasi.
it|Apprendi con la stanza chiusa|Apprendi con la porta interna aperta|Raccoglie osservazioni PID separate per questa condizione senza modificare i guadagni attivi. Richiede sensori di contatto verificati nella stanza.
ja|部屋を閉めた状態で学習|室内ドアを開けた状態で学習|現在のゲインは変更せず、この状態の PID 観測を別に収集します。部屋の開閉センサーの確認が必要です。
ko|방이 닫힌 상태에서 학습|실내 문이 열린 상태에서 학습|활성 게인을 변경하지 않고 이 조건의 PID 관측치를 별도로 수집합니다. 검증된 방의 개폐 센서가 필요합니다.
nb|Lær når rommet er lukket|Lær når innerdøren er åpen|Samler separate PID-observasjoner for denne tilstanden uten å endre de aktive forsterkningene. Krever verifiserte romkontakter.
nl|Leren met afgesloten kamer|Leren met open binnendeur|Verzamelt aparte PID-waarnemingen voor deze situatie zonder de actieve versterkingen te wijzigen. Geverifieerde contactsensoren in de kamer zijn vereist.
pl|Ucz się przy zamkniętym pomieszczeniu|Ucz się przy otwartych drzwiach wewnętrznych|Zbiera oddzielne obserwacje PID dla tego stanu bez zmiany aktywnych nastaw. Wymaga zweryfikowanych czujników otwarcia w pomieszczeniu.
pt|Aprender com a divisão fechada|Aprender com a porta interior aberta|Recolhe observações PID separadas para esta condição sem alterar os ganhos ativos. Requer sensores de contacto verificados na divisão.
pt-BR|Aprender com o cômodo fechado|Aprender com a porta interna aberta|Coleta observações de PID separadas para essa condição sem alterar os ganhos ativos. Requer sensores de contato verificados no cômodo.
ro|Învață cu încăperea închisă|Învață cu ușa interioară deschisă|Colectează observații PID separate pentru această stare fără a modifica valorile active. Sunt necesari senzori de contact verificați în încăpere.
ru|Обучение при закрытой комнате|Обучение при открытой внутренней двери|Собирает отдельные наблюдения ПИД для этого состояния, не меняя активные коэффициенты. Требуются проверенные датчики открытия в комнате.
sk|Učiť sa pri uzatvorenej miestnosti|Učiť sa pri otvorených vnútorných dverách|Zhromažďuje samostatné pozorovania PID pre tento stav bez zmeny aktívnych parametrov. Vyžaduje overené kontakty v miestnosti.
sr|Uči kada je prostorija zatvorena|Uči kada su unutrašnja vrata otvorena|Prikuplja zasebna PID opažanja za ovo stanje bez menjanja aktivnih pojačanja. Potrebni su provereni kontakti u prostoriji.
sv|Lär när rummet är stängt|Lär när innerdörren är öppen|Samlar separata PID-observationer för tillståndet utan att ändra aktiva förstärkningsvärden. Verifierade rumskontakter krävs.
ta|அறை மூடியிருக்கும்போது கற்றல்|உட்புறக் கதவு திறந்திருக்கும்போது கற்றல்|செயலில் உள்ள கெயின்களை மாற்றாமல் இந்த நிலைக்கான PID கண்காணிப்புகளைத் தனியாகச் சேகரிக்கும். சரிபார்க்கப்பட்ட அறைத் தொடர்பு உணரிகள் தேவை.
th|เรียนรู้เมื่อปิดห้อง|เรียนรู้เมื่อประตูภายในเปิดอยู่|เก็บข้อมูลสังเกต PID สำหรับสภาวะนี้แยกต่างหากโดยไม่เปลี่ยนค่าเกนที่ใช้งาน ต้องมีเซ็นเซอร์เปิดปิดในห้องที่ตรวจสอบแล้ว
tr|Oda kapalıyken öğren|İç kapı açıkken öğren|Etkin kazançları değiştirmeden bu koşul için ayrı PID gözlemleri toplar. Doğrulanmış oda kontakları gerekir.
uk|Навчання при зачиненій кімнаті|Навчання при відчинених внутрішніх дверях|Збирає окремі спостереження ПІД для цього стану, не змінюючи активні коефіцієнти. Потрібні перевірені датчики відкриття в кімнаті.
ur|کمرہ بند ہونے پر سیکھیں|اندرونی دروازہ کھلا ہونے پر سیکھیں|فعال گین بدلے بغیر اس حالت کے لیے الگ PID مشاہدات جمع کرتا ہے۔ کمرے کے تصدیق شدہ رابطہ سینسر درکار ہیں۔
vi|Học khi phòng đóng kín|Học khi cửa trong nhà mở|Thu thập quan sát PID riêng cho điều kiện này mà không đổi hệ số đang dùng. Cần cảm biến tiếp điểm trong phòng đã được xác minh.
zh-Hans|房间关闭时学习|室内门打开时学习|为此条件单独收集 PID 观测数据，不更改当前增益。需要已验证的房间门窗传感器。
zh-Hant|房間關閉時學習|室內門開啟時學習|為此條件獨立收集 PID 觀測資料，不變更目前的增益。需要已驗證的房間門窗感測器。
"""
TEXT = {locale.lower(): dict(zip((*FIELDS, "help"), labels))
        for locale, *labels in (line.split("|") for line in _ROWS.strip().splitlines())}


def words(locale):
    tag = str(locale).replace("_", "-").lower()
    return TEXT.get(tag) or TEXT.get(tag.partition("-")[0]) or TEXT["en"]

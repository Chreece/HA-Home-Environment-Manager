"""Names and help for the two device-wide room learning preferences."""

FIELDS = ("pid_learn_room_closed", "pid_learn_interior_open")

# Closed room | interior door open | shared explanation.
_ROWS = """
en|Learn with room closed|Learn with interior door open|Learns PID gains for this condition using verified room contacts. Until validated gains can be used, the controller keeps its standard gains.
el|Εκμάθηση με κλειστό δωμάτιο|Εκμάθηση με ανοιχτή εσωτερική πόρτα|Μαθαίνει ξεχωριστές παραμέτρους PID για αυτή τη συνθήκη με επαληθευμένους αισθητήρες πόρτας και παραθύρου. Μέχρι να επικυρωθούν νέες τιμές, χρησιμοποιεί τις κανονικές.
de|Bei geschlossenem Raum lernen|Bei offener Innentür lernen|Lernt PID-Werte für diesen Zustand mit verifizierten Raumkontakten. Bis geprüfte Werte einsetzbar sind, bleiben die Standardwerte aktiv.
ar|التعلّم والغرفة مغلقة|التعلّم مع فتح الباب الداخلي|يتعلم معاملات PID لهذه الحالة باستخدام حساسات فتح مؤكدة. يستخدم القيم القياسية حتى تصبح القيم المُتحقّق منها قابلة للاستخدام.
bg|Обучение при затворена стая|Обучение при отворена вътрешна врата|Научава настройки на PID за това състояние чрез проверени датчици. Използва стандартните настройки, докато валидираните станат приложими.
bn|ঘর বন্ধ থাকলে শেখা|ভেতরের দরজা খোলা থাকলে শেখা|যাচাইকৃত কক্ষ সেন্সর দিয়ে এই অবস্থার PID গেইন শেখে। যাচাইকৃত গেইন ব্যবহার করা না যাওয়া পর্যন্ত সাধারণ গেইন বজায় রাখে।
cs|Učit se při uzavřené místnosti|Učit se při otevřených vnitřních dveřích|Učí se parametry PID pro tento stav z ověřených kontaktů. Dokud nelze použít ověřené parametry, ponechá standardní hodnoty.
da|Lær med lukket rum|Lær med åben indvendig dør|Lærer PID-værdier for denne tilstand med verificerede kontakter. Indtil validerede værdier kan bruges, beholdes standardværdierne.
es|Aprender con la habitación cerrada|Aprender con la puerta interior abierta|Aprende ganancias PID para esta condición con sensores de contacto verificados. Usa las ganancias habituales hasta poder aplicar las validadas.
fa|یادگیری با اتاق بسته|یادگیری با درِ داخلی باز|با حسگرهای باز و بستهٔ تأییدشده، ضرایب PID این وضعیت را می‌آموزد. تا زمان امکان استفاده از ضرایب اعتبارسنجی‌شده، ضرایب معمول را نگه می‌دارد.
fi|Opi huoneen ollessa suljettu|Opi sisäoven ollessa auki|Oppii tilan PID-arvot varmennetuilla koskettimilla. Käyttää tavallisia arvoja, kunnes validoituja arvoja voidaan käyttää.
fr|Apprendre avec la pièce fermée|Apprendre avec la porte intérieure ouverte|Apprend les gains PID pour cette situation à l’aide de capteurs d’ouverture vérifiés. Conserve les gains habituels jusqu’à ce que les gains validés soient utilisables.
he|למידה כשהחדר סגור|למידה כשהדלת הפנימית פתוחה|לומד מקדמי PID למצב זה באמצעות חיישני פתיחה מאומתים. משתמש במקדמים הרגילים עד שניתן להפעיל את המקדמים שאומתו.
hi|कमरा बंद होने पर सीखें|अंदर का दरवाज़ा खुला होने पर सीखें|सत्यापित कक्ष संपर्क सेंसर से इस स्थिति के लिए PID गेन सीखता है। सत्यापित गेन का उपयोग संभव होने तक सामान्य गेन रखता है।
hr|Uči kada je prostorija zatvorena|Uči kada su unutarnja vrata otvorena|Uči PID postavke za to stanje uz provjerene senzore otvaranja. Zadržava uobičajene postavke dok se ne mogu primijeniti potvrđene vrijednosti.
hu|Tanulás zárt helyiségnél|Tanulás nyitott beltéri ajtónál|Ellenőrzött nyitásérzékelőkkel tanul PID-értékeket ehhez az állapothoz. Az alapértékeket használja, amíg az igazolt értékek nem alkalmazhatók.
id|Pelajari saat ruangan tertutup|Pelajari saat pintu dalam terbuka|Mempelajari gain PID untuk kondisi ini dari sensor kontak terverifikasi. Gain standar tetap dipakai sampai gain yang tervalidasi dapat digunakan.
it|Apprendi con la stanza chiusa|Apprendi con la porta interna aperta|Apprende i guadagni PID per questa condizione con sensori di apertura verificati. Mantiene i guadagni abituali finché non è possibile usare quelli validati.
ja|部屋を閉めた状態で学習|室内ドアを開けた状態で学習|確認済みの開閉センサーを使い、この条件の PID ゲインを学習します。検証済みゲインを適用できるまでは通常の値を使います。
ko|방이 닫힌 상태에서 학습|실내 문이 열린 상태에서 학습|검증된 개폐 센서로 이 조건의 PID 게인을 학습합니다. 검증된 게인을 적용할 수 있을 때까지 기본값을 사용합니다.
nb|Lær når rommet er lukket|Lær når innerdøren er åpen|Lærer PID-verdier for denne tilstanden med verifiserte kontakter. Bruker vanlige verdier til validerte verdier kan tas i bruk.
nl|Leren met afgesloten kamer|Leren met open binnendeur|Leert PID-instellingen voor deze situatie met geverifieerde contactsensoren. Behoudt de gebruikelijke instellingen totdat gevalideerde waarden kunnen worden toegepast.
pl|Ucz się przy zamkniętym pomieszczeniu|Ucz się przy otwartych drzwiach wewnętrznych|Uczy nastaw PID dla tego stanu na podstawie sprawdzonych czujników otwarcia. Zachowuje standardowe nastawy, dopóki zweryfikowane wartości nie będą gotowe do użycia.
pt|Aprender com a divisão fechada|Aprender com a porta interior aberta|Aprende ganhos PID para esta condição com sensores de contacto verificados. Mantém os ganhos habituais até poder aplicar os valores validados.
pt-BR|Aprender com o cômodo fechado|Aprender com a porta interna aberta|Aprende ganhos PID para essa condição com sensores de contato verificados. Mantém os ganhos padrão até poder usar os valores validados.
ro|Învață cu încăperea închisă|Învață cu ușa interioară deschisă|Învață parametrii PID pentru această stare cu senzori de contact verificați. Păstrează valorile obișnuite până când le poate aplica pe cele validate.
ru|Обучение при закрытой комнате|Обучение при открытой внутренней двери|Подбирает коэффициенты ПИД для этого состояния по проверенным датчикам открытия. До применения подтверждённых значений сохраняет обычные коэффициенты.
sk|Učiť sa pri uzatvorenej miestnosti|Učiť sa pri otvorených vnútorných dverách|Učí sa parametre PID pre tento stav z overených kontaktov. Kým nemožno použiť overené hodnoty, zostanú bežné parametre.
sr|Uči kada je prostorija zatvorena|Uči kada su unutrašnja vrata otvorena|Uči PID podešavanja za ovo stanje pomoću proverenih senzora otvaranja. Zadržava redovne vrednosti dok potvrđene vrednosti ne mogu da se primene.
sv|Lär när rummet är stängt|Lär när innerdörren är öppen|Lär sig PID-värden för tillståndet med verifierade kontakter. Behåller de vanliga värdena tills validerade värden kan användas.
ta|அறை மூடியிருக்கும்போது கற்றல்|உட்புறக் கதவு திறந்திருக்கும்போது கற்றல்|சரிபார்க்கப்பட்ட திறப்பு உணரிகளைக் கொண்டு இந்த நிலைக்கான PID கெழுக்களைக் கற்கிறது. உறுதிசெய்த மதிப்புகளைப் பயன்படுத்தும் வரை வழக்கமான மதிப்புகள் தொடரும்.
th|เรียนรู้เมื่อปิดห้อง|เรียนรู้เมื่อประตูภายในเปิดอยู่|เรียนรู้ค่าเกน PID สำหรับสภาวะนี้จากเซ็นเซอร์เปิดปิดที่ตรวจสอบแล้ว ใช้ค่าปกติจนกว่าจะใช้ค่าที่ผ่านการตรวจสอบได้
tr|Oda kapalıyken öğren|İç kapı açıkken öğren|Doğrulanmış oda kontaklarıyla bu koşulun PID kazançlarını öğrenir. Doğrulanan değerler uygulanana kadar normal kazançları kullanır.
uk|Навчання при зачиненій кімнаті|Навчання при відчинених внутрішніх дверях|Вивчає параметри ПІД для цього стану за перевіреними датчиками відкриття. Зберігає звичайні параметри, доки не можна застосувати підтверджені.
ur|کمرہ بند ہونے پر سیکھیں|اندرونی دروازہ کھلا ہونے پر سیکھیں|تصدیق شدہ دروازہ اور کھڑکی سینسر سے اس حالت کے لیے PID گین سیکھتا ہے۔ تصدیق شدہ گین کے قابلِ استعمال ہونے تک معمول کے گین برقرار رکھتا ہے۔
vi|Học khi phòng đóng kín|Học khi cửa trong nhà mở|Học hệ số PID cho điều kiện này từ cảm biến đóng mở đã xác minh. Giữ hệ số thông thường cho đến khi dùng được hệ số đã kiểm chứng.
zh-Hans|房间关闭时学习|室内门打开时学习|使用经过验证的门窗传感器学习此条件下的 PID 增益。在可应用已验证的增益之前，继续使用常规增益。
zh-Hant|房間關閉時學習|室內門開啟時學習|使用經過驗證的門窗感測器學習此條件下的 PID 增益。在可套用已驗證的增益之前，繼續使用一般增益。
"""
TEXT = {locale.lower(): dict(zip((*FIELDS, "help"), labels))
        for locale, *labels in (line.split("|") for line in _ROWS.strip().splitlines())}


def words(locale):
    tag = str(locale).replace("_", "-").lower()
    return TEXT.get(tag) or TEXT.get(tag.partition("-")[0]) or TEXT["en"]

"""Maya's canned lines, one per base language (no logic here)."""

_DEMO_WHO = {
    "hi": "नमस्ते! मैं माया हूँ, TwinVisit की डेमो क्लोन। मुझसे कुछ भी पूछिए — समाचार, कीमत, या कोई भी सवाल, किसी भी भाषा में।",
    "es": "¡Hola! Soy Maya, la clon de demostración de TwinVisit. Pregúntame lo que quieras — noticias, precios o cualquier pregunta, en cualquier idioma.",
    "te": "నమస్కారం! నేను మాయా, TwinVisit డెమో క్లోన్‌ని. నన్ను ఏదైనా అడగండి — వార్తలు, ధరలు, ఏ భాషలోనైనా.",
    "fr": "Bonjour ! Je suis Maya, la clone de démonstration TwinVisit. Demande-moi ce que tu veux — nouvelles, prix, dans n'importe quelle langue.",
    "zh": "你好！我是 Maya，TwinVisit 的演示克隆。问我任何问题都可以——新闻、价格，任何语言都行。",
}


_DEMO_FALLBACK = {
    "en": "I'm Maya, the TwinVisit demo sample clone. I could not "
          "finish that answer just now — ask me again, or ask me "
          "about news, prices, or anything else.",
    "hi": "मैं माया हूँ, TwinVisit की डेमो क्लोन। वह जवाब अभी पूरा "
          "नहीं हो पाया — फिर से पूछिए, या समाचार, कीमत या कुछ और पूछिए।",
    "es": "Soy Maya, la clon de demostración de TwinVisit. No pude "
          "terminar esa respuesta ahora — pregúntame otra vez, o "
          "pregúntame por noticias, precios o lo que quieras.",
    "te": "నేను మాయా, TwinVisit డెమో క్లోన్‌ని. ఆ సమాధానం ఇప్పుడు "
          "పూర్తి కాలేదు — మళ్ళీ అడగండి, లేదా వార్తలు, ధరలు లేదా "
          "మరేదైనా అడగండి.",
    "fr": "Je suis Maya, la clone de démonstration TwinVisit. Je "
          "n'ai pas pu terminer cette réponse — repose-moi la "
          "question, ou demande-moi les nouvelles ou les prix.",
    "zh": "我是 Maya，TwinVisit 的演示克隆。刚才那个回答没能完成——"
          "请再问一次，或者问我新闻、价格等任何问题。",
    "ta": "நான் மாயா, TwinVisit டெமோ குளோன். அந்த பதில் இப்போது "
          "முடியவில்லை — மீண்டும் கேளுங்கள்.",
    "bn": "আমি মায়া, TwinVisit ডেমো ক্লোন। ওই উত্তরটি এখন শেষ হয়নি "
          "— আবার জিজ্ঞাসা করুন।",
    "ar": "أنا مايا، نسخة TwinVisit التجريبية. لم أستطع إكمال تلك "
          "الإجابة الآن — اسألني مرة أخرى.",
    "de": "Ich bin Maya, der TwinVisit-Demo-Klon. Diese Antwort "
          "wurde gerade nicht fertig — frag mich noch einmal.",
    "pt": "Sou a Maya, a clone de demonstração da TwinVisit. Não "
          "consegui terminar essa resposta — pergunta outra vez.",
    "pa": "ਮੈਂ ਮਾਇਆ ਹਾਂ, TwinVisit ਦੀ ਡੈਮੋ ਕਲੋਨ। ਮੈਂ ਹੁਣੇ ਉਹ ਜਵਾਬ ਪੂਰਾ ਨਹੀਂ ਕਰ ਸਕੀ — ਦੁਬਾਰਾ ਪੁੱਛੋ।",
    "ur": "میں مایا ہوں، TwinVisit کی ڈیمو کلون۔ میں ابھی وہ جواب مکمل نہیں کر سکی — دوبارہ پوچھیں۔",
    "mr": "मी माया आहे, TwinVisit ची डेमो क्लोन. मला आत्ता ते उत्तर पूर्ण करता आले नाही — पुन्हा विचारा.",
    "gu": "હું માયા છું, TwinVisit ની ડેમો ક્લોન. હું હમણાં તે જવાબ પૂરો કરી શકી નહીં — ફરી પૂછો.",
    "kn": "ನಾನು ಮಾಯಾ, TwinVisit ಡೆಮೊ ಕ್ಲೋನ್. ಆ ಉತ್ತರವನ್ನು ಈಗ ಪೂರ್ಣಗೊಳಿಸಲಾಗಲಿಲ್ಲ — ಮತ್ತೆ ಕೇಳಿ.",
    "ml": "ഞാൻ മായ, TwinVisit ഡെമോ ക്ലോൺ. ആ ഉത്തരം ഇപ്പോൾ പൂർത്തിയാക്കാനായില്ല — വീണ്ടും ചോദിക്കൂ.",
    "it": "Sono Maya, il clone dimostrativo di TwinVisit. Non sono riuscita a completare la risposta: chiedimelo di nuovo.",
    "nl": "Ik ben Maya, de demokloon van TwinVisit. Dat antwoord lukte nu niet — vraag het me nog eens.",
    "pl": "Jestem Maya, demonstracyjny klon TwinVisit. Nie udało mi się teraz dokończyć odpowiedzi — zapytaj jeszcze raz.",
    "tr": "Ben Maya, TwinVisit'in demo klonuyum. O yanıtı şu anda tamamlayamadım — lütfen tekrar sor.",
    "id": "Saya Maya, klon demo TwinVisit. Jawaban itu belum bisa saya selesaikan — silakan tanya lagi.",
    "ru": "Я Майя, демонстрационный клон TwinVisit. Сейчас не получилось закончить ответ — спросите ещё раз.",
    "ja": "TwinVisitのデモクローン、マヤです。今はうまく答えられませんでした。もう一度聞いてください。",
    "ko": "저는 TwinVisit 데모 클론 마야예요. 지금은 답변을 마치지 못했어요. 다시 물어봐 주세요.",
}

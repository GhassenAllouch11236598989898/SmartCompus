"""SA-61 — Messages rédigés par le backend (pas par le LLM), en français, Arabizi et tunisien (graphie arabe).

Ils servent quand le LLM n'est pas nécessaire (salutation, précision demandée), quand il est indisponible
(réponse construite à partir des faits vérifiés) et pour **l'état des actions** : seul le backend annonce qu'une
demande est enregistrée, en attente ou exécutée.
"""

from app.models.applications import MessageLanguage

_FR, _AZ, _TN = "fr", "arabizi", "tn_darija"

TEXTS: dict[str, dict[str, str]] = {
    "greeting": {
        _FR: "Bonjour ! Je suis l'assistant SmartCampus de l'IIT et de l'ISB. Je peux vous renseigner sur les "
             "formations, les conditions d'admission et les frais, vous orienter selon votre profil et préparer "
             "une préinscription ou un rendez-vous.",
        _AZ: "Aslema ! Ena l'assistant SmartCampus mta3 l'IIT w l'ISB. Najem n3awnek 3al formations, chourout "
             "el admission w el flous, nwajhek 7asb profilek w nhadherlek préinscription walla rendez-vous.",
        _TN: "عسلامة ! أنا المساعد متاع SmartCampus للـ IIT و ISB. نجم نعاونك على التكوينات، شروط القبول والمصاريف، "
             "نوجهك حسب البروفيل متاعك ونحضرلك تسجيل أولي ولا موعد.",
    },
    "out_of_scope": {
        _FR: "Je ne peux répondre qu'aux questions sur les études à l'IIT et à l'ISB : formations, admission, "
             "frais, orientation et démarches. Que souhaitez-vous savoir ?",
        _AZ: "Ena najem njewbek ken 3al 9raya fel IIT w l'ISB : formations, admission, flous, orientation. "
             "Chnowa t7eb ta3ref ?",
        _TN: "نجم نجاوبك كان على القراية في IIT و ISB : التكوينات، القبول، المصاريف والتوجيه. شنوة تحب تعرف ؟",
    },
    "clarify_program": {
        _FR: "De quelle formation s'agit-il ? Formations disponibles :",
        _AZ: "Ama formation t9sed ? El formations el mawjoudin :",
        _TN: "أما تكوين تقصد ؟ التكوينات الموجودة :",
    },
    "clarify_two_programs": {
        _FR: "Quelles formations voulez-vous comparer ? Citez-en au moins deux parmi :",
        _AZ: "Ama formations t7eb tcompari ? 9oulli zouz 3al a9al mel lista :",
        _TN: "أما تكوينات تحب تقارن ؟ قلي زوز على الأقل من :",
    },
    "facts_intro": {
        _FR: "Voici les informations officielles :",
        _AZ: "Hedhom el ma3loumet el officielles :",
        _TN: "هاذوما المعلومات الرسمية :",
    },
    "passages_intro": {
        _FR: "Je ne peux pas rédiger de réponse pour le moment ; voici les passages des documents officiels "
             "les plus pertinents :",
        _AZ: "Ma najemch nekteb jaweb tawa ; hedhom les passages el a9reb mel documents officiels :",
        _TN: "ما نجمش نكتب جواب توا ؛ هاذوما المقاطع الأقرب من الوثائق الرسمية :",
    },
    "documents_unavailable": {
        _FR: "La recherche dans les documents officiels est momentanément indisponible. Réessayez plus tard ou "
             "contactez le service des admissions.",
        _AZ: "El recherche fel documents officiels mich mawjouda tawa. 3awed ba3d chwaya walla kallem service "
             "des admissions.",
        _TN: "البحث في الوثائق الرسمية موش متوفر توا. عاود بعد شوية ولا كلم مصلحة القبول.",
    },
    "not_found": {
        _FR: "Je n'ai pas trouvé cette information dans les sources officielles publiées.",
        _AZ: "Ma l9itech el ma3louma hedhi fel sources officielles.",
        _TN: "ما لقيتش المعلومة هذي في المصادر الرسمية.",
    },
    "quiz_unavailable": {
        _FR: "La génération de QCM par l'assistant n'est pas encore disponible : le QCM de positionnement est "
             "proposé par l'établissement après la préinscription.",
        _AZ: "El QCM mta3 l'assistant mazel mich disponible : l'établissement yeb3athlek el QCM ba3d el "
             "préinscription.",
        _TN: "توليد الـ QCM مازال موش متوفر : المؤسسة تبعثلك الـ QCM بعد التسجيل الأولي.",
    },
    "campaign_closed": {
        _FR: "Aucune campagne d'admission n'est ouverte actuellement pour cet établissement : la demande ne peut "
             "pas être préparée.",
        _AZ: "Ma famma 7atta campagne d'admission ma7loula tawa l'établissement hedha.",
        _TN: "ما فما حتى حملة قبول مفتوحة توا للمؤسسة هذي.",
    },
    "action_pending_preinscription": {
        _FR: "J'ai préparé une demande de préinscription en {program} (demande n° {ref}). Ce n'est PAS encore une "
             "préinscription : confirmez-la depuis votre compte candidat, puis un responsable de l'établissement "
             "la validera.",
        _AZ: "7adhertlek demande de préinscription fi {program} (demande n° {ref}). Mazelt mich préinscription : "
             "lazem tconfirmiha men compte candidat mte3ek, ba3d responsable mel établissement yvalidiha.",
        _TN: "حضرتلك طلب تسجيل أولي في {program} (طلب عدد {ref}). مازال موش تسجيل : لازم تأكدو من الحساب "
             "متاعك، ومن بعد مسؤول من المؤسسة يصادق عليه.",
    },
    "action_pending_appointment": {
        _FR: "J'ai préparé une demande de rendez-vous ({target}, demande n° {ref}). Le rendez-vous n'est PAS encore "
             "fixé : confirmez la demande depuis votre compte candidat ; un responsable fixera ensuite la date.",
        _AZ: "7adhertlek demande de rendez-vous ({target}, demande n° {ref}). Mazel mich fixé : confirmiha men "
             "compte mte3ek, ba3d responsable y9olek 3al date.",
        _TN: "حضرتلك طلب موعد ({target}، طلب عدد {ref}). مازال موش مثبت : أكدو من الحساب متاعك، ومن بعد مسؤول "
             "يعطيك التاريخ.",
    },
    "action_forbidden": {
        _FR: "Cette démarche ne peut être préparée que par le candidat lui-même (compte candidat ou visiteur).",
        _AZ: "El démarche hedhi ynajem y7adherha ken el candidat bidou.",
        _TN: "الإجراء هذا ينجم يحضرو كان المترشح بيدو.",
    },
    "tool_timeout": {
        _FR: "Un service a mis trop de temps à répondre : une partie de la réponse n'a pas pu être obtenue.",
        _AZ: "Service tawwel barcha : jeweb partie mel talba ma najemtech nekhou.",
        _TN: "خدمة طولت برشا : جزء من الجواب ما نجمتش نجيبو.",
    },
    "step_limit": {
        _FR: "Votre demande comporte trop d'étapes : j'ai répondu à la première partie. Posez la suite dans un "
             "nouveau message.",
        _AZ: "Talebtek fiha barcha étapes : jawebt 3al partie lowla. Ab3ath el ba9i fi message ekher.",
        _TN: "طلبك فيه برشا مراحل : جاوبت على الجزء الأول. ابعث الباقي في ميساج آخر.",
    },
    "error": {
        _FR: "Désolé, je ne peux pas traiter votre demande pour le moment. Réessayez dans un instant.",
        _AZ: "Sorry, ma najemch nkammel talebtek tawa. 3awed ba3d chwaya.",
        _TN: "سامحني، ما نجمش نكمل طلبك توا. عاود بعد شوية.",
    },
}

NEXT_QUESTIONS: dict[str, dict[str, str]] = {
    "niveau": {
        _FR: "Quel est votre niveau d'études actuel (terminale, bachelier, bac+2...) ?",
        _AZ: "Chnowa niveau mte3ek tawa (terminale, bac, bac+2...) ?",
        _TN: "شنوة المستوى الدراسي متاعك توا (باكالوريا، باك+2...) ؟",
    },
    "section_bac": {
        _FR: "Quelle est votre section du bac (mathématiques, sciences, informatique, économie...) ?",
        _AZ: "Chnowa section el bac mte3ek (math, sciences, info, éco...) ?",
        _TN: "شنوة شعبة الباك متاعك (رياضيات، علوم، إعلامية، اقتصاد...) ؟",
    },
    "moyenne": {
        _FR: "Quelle est votre moyenne au bac (ou votre moyenne actuelle) ?",
        _AZ: "9adech moyenne mte3ek fel bac ?",
        _TN: "قداش المعدل متاعك في الباك ؟",
    },
    "interets": {
        _FR: "Quels domaines vous intéressent (informatique, IA, gestion, marketing...) ?",
        _AZ: "Chnowa el domaines elli t7ebhom (info, IA, gestion, marketing...) ?",
        _TN: "شنوة المجالات اللي تحبها (إعلامية، ذكاء اصطناعي، تصرف، ماركتينغ...) ؟",
    },
}


def lang_key(language: str | MessageLanguage | None) -> str:
    value = language.value if isinstance(language, MessageLanguage) else (language or "fr")
    if value in (_AZ, "mixed"):
        return _AZ
    if value in (_TN, "ar"):
        return _TN
    return _FR


def text(key: str, language: str | MessageLanguage | None, **values: str) -> str:
    template = TEXTS[key][lang_key(language)]
    return template.format(**values) if values else template


def next_question(field: str, language: str | MessageLanguage | None) -> str | None:
    texts = NEXT_QUESTIONS.get(field)
    return texts[lang_key(language)] if texts else None

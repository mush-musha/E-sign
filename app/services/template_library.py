"""Ready-made templates shared with every organisation (five, in English – see ENABLED).

Each template is a generated A4 PDF with roles (who signs, in which order) and fields placed for
each role: the blanks to fill in, initials, signature, name and date. Organisations pick one
under Templates › Use, or in Bulk send. They are starting points: have them reviewed for your
jurisdiction before relying on them.

`install()` adds missing templates and refreshes the ones it owns when LIBRARY_VERSION changes;
it never touches templates an organisation created.
"""
from __future__ import annotations

import io

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import simpleSplit
from reportlab.pdfgen import canvas

from .. import storage
from ..extensions import db
from ..models import Field, Setting, Template
from ..security import sha256_hex

LIBRARY_VERSION = "3"
# Installed templates (English only). The other specs below stay available for later.
ENABLED = ("EMPLOYMENT", "NDA", "SERVICES", "LOAN", "LEASE")
LANGUAGES = ("en",)
W, H = A4
M = 62  # page margin
INK, MUTED, LINE, ACCENT = HexColor("#0f172a"), HexColor("#64748b"), HexColor("#cbd5e1"), HexColor("#1d4ed8")

T = {
    "en": {"between": "Between", "and": "And", "signatures": "Signatures", "name": "Name", "date": "Date",
           "signature": "Signature", "page": "Page {n} of {t}", "initials": "Initials",
           "intro": "The parties agree as follows."},
    "fr": {"between": "Entre", "and": "Et", "signatures": "Signatures", "name": "Nom", "date": "Date",
           "signature": "Signature", "page": "Page {n} sur {t}", "initials": "Paraphe",
           "intro": "Les parties conviennent de ce qui suit."},
}

# Each template: roles [(key, name, role)], parties: [(role_key, [blanks…])], clauses, blanks: (label, role_key, type)
LIBRARY = [
    {
        "code": "EMPLOYMENT", "category": "HR",
        "en": {
            "name": "Employment contract",
            "description": "Fixed or open-ended employment: job, start date, pay, hours, leave, termination.",
            "roles": ["Employer", "Employee"],
            "parties": [("employer", ["Company name", "Represented by"]),
                        ("employee", ["Full name", "ID / passport number", "Address"])],
            "clauses": [
                ("Position", "The Employer hires the Employee, who accepts, for the position below. The Employee "
                             "will perform the duties described in the job description and any reasonable related tasks.",
                 [("Job title", "employer"), ("Workplace", "employer")]),
                ("Start date and trial period", "Employment starts on the date below. The first three months are a "
                                                "trial period during which either party may end the contract with "
                                                "one week's notice.", [("Start date", "employer")]),
                ("Pay", "The Employer pays the gross monthly salary below at the end of each month, less the "
                        "deductions required by law.", [("Gross monthly salary (FCFA)", "employer")]),
                ("Working hours", "Normal working time is 40 hours per week. Overtime is paid or compensated as "
                                  "provided by the labour code and the applicable collective agreement.", []),
                ("Leave", "The Employee is entitled to paid annual leave as provided by law, taken at dates agreed "
                          "with the Employer.", []),
                ("Confidentiality", "The Employee keeps confidential all information about the Employer, its "
                                    "customers and its business, during and after employment.", []),
                ("Termination", "After the trial period, either party may end the contract by giving the notice "
                                "required by law, in writing. Serious misconduct allows termination without notice.", []),
                ("Applicable law", "This contract is governed by the labour code of the country where the work "
                                   "is performed.", []),
            ],
            "message": "Please review and sign your employment contract.",
        },
        "fr": {
            "name": "Contrat de travail",
            "description": "Contrat à durée déterminée ou indéterminée : poste, date d'entrée, salaire, horaires, congés, rupture.",
            "roles": ["Employeur", "Salarié"],
            "parties": [("employer", ["Raison sociale", "Représenté par"]),
                        ("employee", ["Nom complet", "N° de pièce d'identité", "Adresse"])],
            "clauses": [
                ("Poste", "L'Employeur engage le Salarié, qui accepte, au poste ci-dessous. Le Salarié exercera les "
                          "fonctions décrites dans sa fiche de poste et toute tâche connexe raisonnable.",
                 [("Intitulé du poste", "employer"), ("Lieu de travail", "employer")]),
                ("Date d'entrée et période d'essai", "Le contrat prend effet à la date ci-dessous. Les trois premiers "
                                                     "mois constituent une période d'essai pendant laquelle chaque partie "
                                                     "peut mettre fin au contrat avec un préavis d'une semaine.",
                 [("Date d'entrée", "employer")]),
                ("Rémunération", "L'Employeur verse le salaire mensuel brut ci-dessous à la fin de chaque mois, "
                                 "déduction faite des retenues légales.", [("Salaire mensuel brut (FCFA)", "employer")]),
                ("Durée du travail", "La durée normale du travail est de 40 heures par semaine. Les heures "
                                     "supplémentaires sont payées ou compensées selon le code du travail et la "
                                     "convention collective applicable.", []),
                ("Congés", "Le Salarié a droit aux congés payés annuels prévus par la loi, pris à des dates "
                           "convenues avec l'Employeur.", []),
                ("Confidentialité", "Le Salarié garde confidentielles toutes les informations relatives à "
                                    "l'Employeur, à ses clients et à ses activités, pendant et après le contrat.", []),
                ("Rupture", "Après la période d'essai, chaque partie peut mettre fin au contrat par écrit en "
                            "respectant le préavis légal. La faute grave permet une rupture sans préavis.", []),
                ("Droit applicable", "Le présent contrat est régi par le code du travail du pays où le travail "
                                     "est exécuté.", []),
            ],
            "message": "Merci de relire et de signer votre contrat de travail.",
        },
        "keys": ["employer", "employee"],
    },
    {
        "code": "NDA", "category": "Legal",
        "en": {
            "name": "Mutual non-disclosure agreement",
            "description": "Both parties protect the confidential information they share for a business discussion.",
            "roles": ["First party", "Second party"],
            "parties": [("party_a", ["Company name", "Represented by", "Address"]),
                        ("party_b", ["Company name", "Represented by", "Address"])],
            "clauses": [
                ("Purpose", "The parties wish to share information to evaluate the business relationship below "
                            "(the Purpose).", [("Purpose", "party_a")]),
                ("Confidential information", "Any information disclosed by one party to the other, in any form, "
                                             "that is marked confidential or that a reasonable person would consider "
                                             "confidential.", []),
                ("Obligations", "Each party uses the other's confidential information only for the Purpose, "
                                "protects it with at least the care it gives its own, and shares it only with "
                                "staff and advisers who need it and are bound by similar duties.", []),
                ("Exceptions", "These duties do not apply to information that is public, already known, "
                               "independently developed, or that must be disclosed by law.", []),
                ("Duration", "This agreement lasts two years from signature; confidentiality duties continue for "
                             "three years after it ends.", []),
                ("Return of information", "On request, each party returns or destroys the other's confidential "
                                          "information.", []),
                ("Applicable law", "This agreement is governed by the law of the country of the First party.", []),
            ],
            "message": "Please sign the confidentiality agreement before we share details.",
        },
        "fr": {
            "name": "Accord de confidentialité réciproque",
            "description": "Les deux parties protègent les informations confidentielles échangées dans le cadre d'un projet.",
            "roles": ["Première partie", "Seconde partie"],
            "parties": [("party_a", ["Raison sociale", "Représentée par", "Adresse"]),
                        ("party_b", ["Raison sociale", "Représentée par", "Adresse"])],
            "clauses": [
                ("Objet", "Les parties souhaitent échanger des informations afin d'évaluer la relation d'affaires "
                          "ci-dessous (l'Objet).", [("Objet", "party_a")]),
                ("Informations confidentielles", "Toute information communiquée par une partie à l'autre, sous "
                                                 "quelque forme que ce soit, marquée confidentielle ou qu'une personne "
                                                 "raisonnable considérerait comme telle.", []),
                ("Obligations", "Chaque partie n'utilise les informations de l'autre que pour l'Objet, les protège "
                                "avec au moins le même soin que les siennes et ne les communique qu'aux personnes qui "
                                "en ont besoin et sont tenues à des obligations similaires.", []),
                ("Exceptions", "Ces obligations ne s'appliquent pas aux informations publiques, déjà connues, "
                               "développées indépendamment ou dont la divulgation est exigée par la loi.", []),
                ("Durée", "Le présent accord est conclu pour deux ans à compter de sa signature ; les obligations "
                          "de confidentialité subsistent trois ans après son terme.", []),
                ("Restitution", "Sur demande, chaque partie restitue ou détruit les informations confidentielles "
                                "de l'autre.", []),
                ("Droit applicable", "Le présent accord est régi par le droit du pays de la Première partie.", []),
            ],
            "message": "Merci de signer l'accord de confidentialité avant tout échange d'informations.",
        },
        "keys": ["party_a", "party_b"],
    },
    {
        "code": "SERVICES", "category": "Commercial",
        "en": {
            "name": "Service agreement",
            "description": "A provider delivers services to a client: scope, price, payment, duration, liability.",
            "roles": ["Service provider", "Client"],
            "parties": [("provider", ["Company name", "Represented by", "Tax ID"]),
                        ("client", ["Company name", "Represented by", "Address"])],
            "clauses": [
                ("Services", "The Service provider performs the services described below, with due skill and "
                             "care and within the agreed time.", [("Description of the services", "provider")]),
                ("Price and payment", "The Client pays the price below. Invoices are payable within 30 days; late "
                                      "payments bear interest at the legal rate.",
                 [("Price (FCFA, excl. tax)", "provider"), ("Payment schedule", "provider")]),
                ("Duration", "This agreement starts on the date below and lasts for the period stated, unless "
                             "ended earlier as provided here.", [("Start date", "provider"), ("Duration", "provider")]),
                ("Client's duties", "The Client gives the Service provider the information, access and decisions "
                                    "needed to perform the services on time.", []),
                ("Liability", "Each party is liable for direct damage it causes. The Service provider's total "
                              "liability is limited to the price paid under this agreement.", []),
                ("Termination", "Either party may end the agreement with 30 days' written notice, or at once if "
                                "the other party seriously breaches it and does not cure the breach within 15 days.", []),
                ("Applicable law", "This agreement is governed by the law of the country of the Service provider.", []),
            ],
            "message": "Please review and sign the service agreement.",
        },
        "fr": {
            "name": "Contrat de prestation de services",
            "description": "Un prestataire réalise des services pour un client : périmètre, prix, paiement, durée, responsabilité.",
            "roles": ["Prestataire", "Client"],
            "parties": [("provider", ["Raison sociale", "Représenté par", "NIF"]),
                        ("client", ["Raison sociale", "Représenté par", "Adresse"])],
            "clauses": [
                ("Prestations", "Le Prestataire réalise les prestations décrites ci-dessous avec diligence et "
                                "dans les délais convenus.", [("Description des prestations", "provider")]),
                ("Prix et paiement", "Le Client paie le prix ci-dessous. Les factures sont payables à 30 jours ; "
                                     "tout retard porte intérêt au taux légal.",
                 [("Prix (FCFA HT)", "provider"), ("Échéancier de paiement", "provider")]),
                ("Durée", "Le contrat prend effet à la date ci-dessous pour la durée indiquée, sauf résiliation "
                          "anticipée prévue ci-après.", [("Date de début", "provider"), ("Durée", "provider")]),
                ("Obligations du Client", "Le Client fournit au Prestataire les informations, accès et décisions "
                                          "nécessaires à la bonne exécution des prestations.", []),
                ("Responsabilité", "Chaque partie répond des dommages directs qu'elle cause. La responsabilité "
                                   "totale du Prestataire est limitée au prix payé au titre du contrat.", []),
                ("Résiliation", "Chaque partie peut résilier le contrat avec un préavis écrit de 30 jours, ou "
                                "immédiatement en cas de manquement grave non réparé dans les 15 jours.", []),
                ("Droit applicable", "Le présent contrat est régi par le droit du pays du Prestataire.", []),
            ],
            "message": "Merci de relire et de signer le contrat de prestation.",
        },
        "keys": ["provider", "client"],
    },
    {
        "code": "LOAN", "category": "Finance",
        "en": {
            "name": "Loan agreement",
            "description": "A lender lends money to a borrower: amount, interest, term, repayment, default.",
            "roles": ["Lender", "Borrower"],
            "parties": [("lender", ["Institution", "Represented by"]),
                        ("borrower", ["Full name", "ID / passport number", "Address", "Phone"])],
            "clauses": [
                ("Loan", "The Lender lends the Borrower, who accepts, the amount below, paid into the Borrower's "
                         "account after signature.", [("Amount (FCFA)", "lender"), ("Purpose of the loan", "lender")]),
                ("Interest", "The loan bears interest at the annual rate below, calculated on the outstanding "
                             "balance.", [("Annual interest rate (%)", "lender")]),
                ("Repayment", "The Borrower repays the loan in the instalments below, on the same day of each "
                              "month, starting on the first repayment date.",
                 [("Number of monthly instalments", "lender"), ("Monthly instalment (FCFA)", "lender"),
                  ("First repayment date", "lender")]),
                ("Early repayment", "The Borrower may repay all or part of the loan early, with no fee beyond "
                                    "interest owed to the date of repayment.", []),
                ("Default", "If an instalment is more than 30 days late, the Lender may, after written notice, "
                            "declare the whole balance immediately due. Late amounts bear default interest.", []),
                ("Borrower's statements", "The Borrower confirms that the information given to the Lender is true "
                                          "and complete.", []),
                ("Applicable law", "This agreement is governed by the law of the country of the Lender.", []),
            ],
            "message": "Please review and sign your loan agreement.",
        },
        "fr": {
            "name": "Contrat de prêt",
            "description": "Un prêteur consent un prêt à un emprunteur : montant, intérêts, durée, remboursement, défaut.",
            "roles": ["Prêteur", "Emprunteur"],
            "parties": [("lender", ["Établissement", "Représenté par"]),
                        ("borrower", ["Nom complet", "N° de pièce d'identité", "Adresse", "Téléphone"])],
            "clauses": [
                ("Prêt", "Le Prêteur consent à l'Emprunteur, qui l'accepte, un prêt du montant ci-dessous, versé "
                         "sur le compte de l'Emprunteur après signature.",
                 [("Montant (FCFA)", "lender"), ("Objet du prêt", "lender")]),
                ("Intérêts", "Le prêt porte intérêt au taux annuel ci-dessous, calculé sur le capital restant dû.",
                 [("Taux d'intérêt annuel (%)", "lender")]),
                ("Remboursement", "L'Emprunteur rembourse le prêt par les mensualités ci-dessous, le même jour de "
                                  "chaque mois, à compter de la première échéance.",
                 [("Nombre de mensualités", "lender"), ("Mensualité (FCFA)", "lender"),
                  ("Date de première échéance", "lender")]),
                ("Remboursement anticipé", "L'Emprunteur peut rembourser tout ou partie du prêt par anticipation, "
                                           "sans frais autres que les intérêts dus à la date du remboursement.", []),
                ("Défaillance", "En cas de retard de plus de 30 jours, le Prêteur peut, après mise en demeure, "
                                "exiger le remboursement immédiat du solde. Les sommes en retard portent intérêts "
                                "de retard.", []),
                ("Déclarations de l'Emprunteur", "L'Emprunteur certifie que les informations fournies au Prêteur "
                                                 "sont exactes et complètes.", []),
                ("Droit applicable", "Le présent contrat est régi par le droit du pays du Prêteur.", []),
            ],
            "message": "Merci de relire et de signer votre contrat de prêt.",
        },
        "keys": ["lender", "borrower"],
    },
    {
        "code": "LEASE", "category": "Property",
        "en": {
            "name": "Residential lease",
            "description": "A landlord rents a home to a tenant: property, rent, deposit, duration, repairs.",
            "roles": ["Landlord", "Tenant"],
            "parties": [("landlord", ["Full name", "Address", "Phone"]),
                        ("tenant", ["Full name", "ID / passport number", "Phone"])],
            "clauses": [
                ("Property", "The Landlord rents to the Tenant the home described below, for use as the Tenant's "
                             "main residence.", [("Address of the property", "landlord"), ("Description (rooms)", "landlord")]),
                ("Duration", "The lease starts on the date below for one year and renews automatically for one "
                             "year at a time unless either party gives notice.", [("Start date", "landlord")]),
                ("Rent", "The Tenant pays the monthly rent below in advance, by the 5th of each month.",
                 [("Monthly rent (FCFA)", "landlord")]),
                ("Deposit", "The Tenant pays the deposit below at signature. It is returned within one month after "
                            "the keys are handed back, less any amounts owed.", [("Deposit (FCFA)", "landlord")]),
                ("Use and repairs", "The Tenant uses the home with care, makes minor repairs and does not sublet "
                                    "without written consent. The Landlord makes major repairs.", []),
                ("Notice", "The Tenant may end the lease with one month's written notice; the Landlord with three "
                           "months' notice, as provided by law.", []),
                ("Applicable law", "This lease is governed by the law of the country where the property is located.", []),
            ],
            "message": "Please review and sign the lease.",
        },
        "fr": {
            "name": "Contrat de bail d'habitation",
            "description": "Un bailleur loue un logement à un locataire : bien, loyer, caution, durée, entretien.",
            "roles": ["Bailleur", "Locataire"],
            "parties": [("landlord", ["Nom complet", "Adresse", "Téléphone"]),
                        ("tenant", ["Nom complet", "N° de pièce d'identité", "Téléphone"])],
            "clauses": [
                ("Bien loué", "Le Bailleur donne en location au Locataire le logement décrit ci-dessous, à usage "
                              "d'habitation principale.", [("Adresse du bien", "landlord"), ("Désignation (pièces)", "landlord")]),
                ("Durée", "Le bail prend effet à la date ci-dessous pour un an et se renouvelle par tacite "
                          "reconduction d'année en année, sauf congé donné par l'une des parties.",
                 [("Date de prise d'effet", "landlord")]),
                ("Loyer", "Le Locataire paie le loyer mensuel ci-dessous d'avance, au plus tard le 5 de chaque mois.",
                 [("Loyer mensuel (FCFA)", "landlord")]),
                ("Caution", "Le Locataire verse la caution ci-dessous à la signature. Elle est restituée dans le "
                            "mois suivant la remise des clés, déduction faite des sommes dues.",
                 [("Caution (FCFA)", "landlord")]),
                ("Usage et entretien", "Le Locataire use du logement en bon père de famille, assure les menues "
                                       "réparations et ne sous-loue pas sans accord écrit. Les grosses réparations "
                                       "incombent au Bailleur.", []),
                ("Congé", "Le Locataire peut donner congé avec un préavis écrit d'un mois ; le Bailleur avec un "
                          "préavis de trois mois, dans les conditions prévues par la loi.", []),
                ("Droit applicable", "Le présent bail est régi par le droit du pays de situation du bien.", []),
            ],
            "message": "Merci de relire et de signer le bail.",
        },
        "keys": ["landlord", "tenant"],
    },
    {
        "code": "ACCOUNT", "category": "Banking",
        "en": {
            "name": "Account opening form",
            "description": "A customer applies to open an account; a bank officer checks identity and approves.",
            "roles": ["Customer", "Bank officer"],
            "parties": [("customer", ["Full name", "Date of birth", "ID / passport number", "Address", "Phone",
                                      "Occupation"]),
                        ("officer", ["Branch", "Account type", "Account number"])],
            "clauses": [
                ("Request", "The Customer asks the bank to open the account above in their name and confirms that "
                            "the information given is true and complete.", []),
                ("Terms", "The Customer has received and accepts the bank's general terms and the price list, which "
                          "form part of this agreement.", []),
                ("Identity checks", "The Customer authorises the bank to check their identity and the origin of "
                                    "funds, as required by anti-money-laundering rules, and to keep copies of the "
                                    "documents provided.", []),
                ("Personal data", "The bank processes the Customer's personal data to manage the account and meet "
                                  "its legal duties. The Customer may access and correct it.", []),
                ("Statements", "Statements are sent by e-mail to the address below unless the Customer asks for "
                               "paper statements.", [("E-mail for statements", "customer")]),
            ],
            "message": "Please complete and sign your account opening form.",
        },
        "fr": {
            "name": "Formulaire d'ouverture de compte",
            "description": "Un client demande l'ouverture d'un compte ; un agent vérifie l'identité et valide.",
            "roles": ["Client", "Agent de la banque"],
            "parties": [("customer", ["Nom complet", "Date de naissance", "N° de pièce d'identité", "Adresse",
                                      "Téléphone", "Profession"]),
                        ("officer", ["Agence", "Type de compte", "Numéro de compte"])],
            "clauses": [
                ("Demande", "Le Client demande à la banque l'ouverture du compte ci-dessus à son nom et certifie "
                            "l'exactitude des informations fournies.", []),
                ("Conditions", "Le Client a reçu et accepte les conditions générales et la grille tarifaire de la "
                               "banque, qui font partie du présent accord.", []),
                ("Vérifications", "Le Client autorise la banque à vérifier son identité et l'origine des fonds, "
                                  "conformément à la réglementation contre le blanchiment, et à conserver une copie "
                                  "des pièces fournies.", []),
                ("Données personnelles", "La banque traite les données personnelles du Client pour gérer le compte "
                                         "et respecter ses obligations légales. Le Client dispose d'un droit d'accès "
                                         "et de rectification.", []),
                ("Relevés", "Les relevés sont envoyés par e-mail à l'adresse ci-dessous, sauf demande de relevés "
                            "papier.", [("E-mail pour les relevés", "customer")]),
            ],
            "message": "Merci de compléter et de signer votre formulaire d'ouverture de compte.",
        },
        "keys": ["customer", "officer"],
    },
    {
        "code": "CONSENT", "category": "Compliance",
        "en": {
            "name": "Consent to personal data processing",
            "description": "One person gives (or refuses) consent to specific uses of their personal data.",
            "roles": ["Signer"],
            "parties": [("signer", ["Full name", "Phone"])],
            "clauses": [
                ("What we collect", "We collect the identity and contact details you give us and the information "
                                    "needed for the purpose below.", [("Purpose", "signer")]),
                ("Your choices", "Tick each use you agree to. You can withdraw your consent at any time by "
                                 "contacting us; this does not affect processing done before.",
                 [("I agree to be contacted about this request", "signer", "checkbox"),
                  ("I agree to receive news and offers by e-mail or SMS", "signer", "checkbox"),
                  ("I agree that my data is shared with partners for this purpose", "signer", "checkbox")]),
                ("Your rights", "You may access, correct or ask us to erase your data, and object to its use, "
                                "as provided by the data protection law.", []),
                ("Retention", "We keep your data only as long as needed for the purpose, then delete it.", []),
            ],
            "message": "Please tell us how we may use your personal data.",
        },
        "fr": {
            "name": "Consentement au traitement des données personnelles",
            "description": "Une personne donne (ou refuse) son consentement à des usages précis de ses données.",
            "roles": ["Signataire"],
            "parties": [("signer", ["Nom complet", "Téléphone"])],
            "clauses": [
                ("Données collectées", "Nous collectons les données d'identité et de contact que vous nous "
                                       "communiquez et les informations nécessaires à la finalité ci-dessous.",
                 [("Finalité", "signer")]),
                ("Vos choix", "Cochez chaque usage que vous acceptez. Vous pouvez retirer votre consentement à tout "
                              "moment en nous contactant, sans effet sur les traitements antérieurs.",
                 [("J'accepte d'être contacté au sujet de cette demande", "signer", "checkbox"),
                  ("J'accepte de recevoir des informations et offres par e-mail ou SMS", "signer", "checkbox"),
                  ("J'accepte que mes données soient transmises à des partenaires pour cette finalité", "signer", "checkbox")]),
                ("Vos droits", "Vous pouvez accéder à vos données, les rectifier, en demander l'effacement et vous "
                               "opposer à leur utilisation, conformément à la loi sur la protection des données.", []),
                ("Conservation", "Vos données ne sont conservées que le temps nécessaire à la finalité, puis "
                                 "supprimées.", []),
            ],
            "message": "Merci de nous indiquer comment nous pouvons utiliser vos données personnelles.",
        },
        "keys": ["signer"],
    },
    {
        "code": "SUPPLY", "category": "Commercial",
        "en": {
            "name": "Supply agreement",
            "description": "A supplier sells goods to a buyer: products, prices, delivery, quality, payment.",
            "roles": ["Supplier", "Buyer"],
            "parties": [("supplier", ["Company name", "Represented by", "Tax ID"]),
                        ("buyer", ["Company name", "Represented by", "Delivery address"])],
            "clauses": [
                ("Products", "The Supplier sells to the Buyer the products below, which meet the agreed "
                             "specifications and applicable standards.", [("Products and quantities", "supplier")]),
                ("Prices", "Prices are those below, fixed for the duration of the agreement unless agreed otherwise "
                           "in writing.", [("Prices (FCFA, excl. tax)", "supplier")]),
                ("Delivery", "The Supplier delivers to the Buyer's address within the time below. Risk passes to "
                             "the Buyer on delivery.", [("Delivery time", "supplier")]),
                ("Acceptance", "The Buyer checks the goods on delivery and reports any defect in writing within "
                               "seven days. Defective goods are replaced or credited.", []),
                ("Payment", "Invoices are payable within the period below from delivery.",
                 [("Payment terms", "supplier")]),
                ("Duration and termination", "This agreement lasts one year and renews unless either party gives "
                                             "30 days' written notice.", []),
                ("Applicable law", "This agreement is governed by the law of the country of the Buyer.", []),
            ],
            "message": "Please review and sign the supply agreement.",
        },
        "fr": {
            "name": "Contrat de fourniture",
            "description": "Un fournisseur vend des biens à un acheteur : produits, prix, livraison, qualité, paiement.",
            "roles": ["Fournisseur", "Acheteur"],
            "parties": [("supplier", ["Raison sociale", "Représenté par", "NIF"]),
                        ("buyer", ["Raison sociale", "Représenté par", "Adresse de livraison"])],
            "clauses": [
                ("Produits", "Le Fournisseur vend à l'Acheteur les produits ci-dessous, conformes aux spécifications "
                             "convenues et aux normes applicables.", [("Produits et quantités", "supplier")]),
                ("Prix", "Les prix sont ceux indiqués ci-dessous, fermes pour la durée du contrat sauf accord écrit "
                         "contraire.", [("Prix (FCFA HT)", "supplier")]),
                ("Livraison", "Le Fournisseur livre à l'adresse de l'Acheteur dans le délai ci-dessous. Les risques "
                              "sont transférés à la livraison.", [("Délai de livraison", "supplier")]),
                ("Réception", "L'Acheteur contrôle les produits à la livraison et signale tout défaut par écrit "
                              "sous sept jours. Les produits défectueux sont remplacés ou crédités.", []),
                ("Paiement", "Les factures sont payables dans le délai ci-dessous à compter de la livraison.",
                 [("Conditions de paiement", "supplier")]),
                ("Durée et résiliation", "Le contrat est conclu pour un an et se renouvelle sauf préavis écrit de "
                                         "30 jours de l'une des parties.", []),
                ("Droit applicable", "Le présent contrat est régi par le droit du pays de l'Acheteur.", []),
            ],
            "message": "Merci de relire et de signer le contrat de fourniture.",
        },
        "keys": ["supplier", "buyer"],
    },
]


# --------------------------------------------------------------------------- PDF layout
class _Doc:
    """Tiny flowing layout on a reportlab canvas that records where each field goes."""

    def __init__(self, lang: str, title: str, brand_roles: list[str]):
        self.lang, self.title, self.roles = lang, title, brand_roles
        self.buf = io.BytesIO()
        self.c = canvas.Canvas(self.buf, pagesize=A4)
        self.page, self.y, self.fields = 1, H - M, []
        self.c.setTitle(title)
        self._header()

    def _header(self):
        c = self.c
        c.setFillColor(ACCENT)
        c.rect(0, H - 6, W, 6, stroke=0, fill=1)
        self.y = H - M

    def _footer(self, total: int | None = None):
        pass

    def need(self, h: float):
        if self.y - h < M + 40:
            self.new_page()

    def new_page(self):
        self.c.showPage()
        self.page += 1
        self._header()

    def field(self, ftype, role, x, y_top, w, h, label=None, required=True):
        self.fields.append({"type": ftype, "role": role, "page": self.page, "x": x / W, "y": (H - y_top) / H,
                            "w": w / W, "h": h / H, "label": label, "required": required})

    def h1(self, text):
        c = self.c
        c.setFillColor(INK)
        c.setFont("Helvetica-Bold", 19)
        for line in simpleSplit(text, "Helvetica-Bold", 19, W - 2 * M):
            c.drawString(M, self.y - 19, line)
            self.y -= 25
        self.y -= 6

    def h2(self, text):
        self.need(40)
        c = self.c
        c.setFillColor(INK)
        c.setFont("Helvetica-Bold", 11)
        c.drawString(M, self.y - 12, text)
        self.y -= 19

    def para(self, text, size=9.6, color=INK, indent=0):
        c = self.c
        lines = simpleSplit(text, "Helvetica", size, W - 2 * M - indent)
        for line in lines:
            self.need(size + 5)
            c.setFillColor(color)
            c.setFont("Helvetica", size)
            c.drawString(M + indent, self.y - size, line)
            self.y -= size + 4.2
        self.y -= 4

    def blank(self, label, role, ftype="text", indent=14):
        """'Label: ________' with a fillable field over the line."""
        self.need(26)
        c = self.c
        if ftype == "checkbox":
            box = 11
            c.setStrokeColor(LINE)
            c.rect(M + indent, self.y - box - 2, box, box, stroke=1, fill=0)
            self.field("checkbox", role, M + indent, self.y - 2, box, box, label=label, required=False)
            c.setFillColor(INK)
            c.setFont("Helvetica", 9.4)
            lines = simpleSplit(label, "Helvetica", 9.4, W - 2 * M - indent - 22)
            for i, line in enumerate(lines):
                c.drawString(M + indent + 20, self.y - 11 - i * 13, line)
            self.y -= max(20, 13 * len(lines) + 6)
            return
        c.setFillColor(MUTED)
        c.setFont("Helvetica", 9)
        lw = c.stringWidth(label + " :" if self.lang == "fr" else label + ":", "Helvetica", 9)
        c.drawString(M + indent, self.y - 13, label + (" :" if self.lang == "fr" else ":"))
        x0 = M + indent + lw + 8
        x1 = W - M
        c.setStrokeColor(LINE)
        c.setLineWidth(0.8)
        c.line(x0, self.y - 16, x1, self.y - 16)
        self.field(ftype, role, x0, self.y - 1, x1 - x0, 15, label=label)
        self.y -= 24

    def signatures(self, roles: list[tuple[str, str]]):
        t = T[self.lang]
        block_h = 120
        rows = (len(roles) + 1) // 2
        self.need(36 + rows * (block_h + 12))
        self.y -= 6
        self.h2(t["signatures"])
        col_w = (W - 2 * M - 18) / 2
        for i, (key, name) in enumerate(roles):
            col, row = i % 2, i // 2
            x = M + col * (col_w + 18)
            top = self.y - row * (block_h + 12)
            c = self.c
            c.setStrokeColor(LINE)
            c.setLineWidth(0.8)
            c.roundRect(x, top - block_h, col_w, block_h, 6, stroke=1, fill=0)
            c.setFillColor(INK)
            c.setFont("Helvetica-Bold", 9.6)
            c.drawString(x + 10, top - 16, name)
            # signature area
            c.setFillColor(MUTED)
            c.setFont("Helvetica", 8)
            c.drawString(x + 10, top - 68, t["signature"])
            c.line(x + 10, top - 60, x + col_w - 10, top - 60)
            self.field("signature", key, x + 10, top - 24, col_w - 20, 34, label=t["signature"])
            # name and date
            c.drawString(x + 10, top - 88, t["name"])
            c.line(x + 48, top - 90, x + col_w - 10, top - 90)
            self.field("name", key, x + 48, top - 76, col_w - 58, 13)
            c.drawString(x + 10, top - 108, t["date"])
            c.line(x + 48, top - 110, x + col_w - 10, top - 110)
            self.field("date", key, x + 48, top - 96, col_w - 58, 13)
        self.y -= rows * (block_h + 12)

    def finish(self) -> tuple[bytes, int]:
        total = self.page
        self.c.save()
        # second pass: page numbers and initials boxes are added by re-drawing footers on a copy
        from pypdf import PdfReader, PdfWriter

        reader = PdfReader(io.BytesIO(self.buf.getvalue()))
        writer = PdfWriter(clone_from=reader)
        t = T[self.lang]
        for i, page in enumerate(writer.pages):
            ov = io.BytesIO()
            c = canvas.Canvas(ov, pagesize=A4)
            c.setFillColor(MUTED)
            c.setFont("Helvetica", 7.5)
            c.drawString(M, 30, f"{self.title}  ·  " + t["page"].format(n=i + 1, t=total))
            # initials boxes, one per role, bottom right (not on the last page: signatures are there)
            if i < total - 1:
                bx = W - M
                for key in reversed(self.roles):
                    bx -= 46
                    c.setStrokeColor(LINE)
                    c.roundRect(bx, 22, 40, 20, 3, stroke=1, fill=0)
                    self.fields.append({"type": "initials", "role": key, "page": i + 1, "x": bx / W,
                                        "y": (H - 42) / H, "w": 40 / W, "h": 20 / H,
                                        "label": t["initials"], "required": True})
            c.save()
            page.merge_page(PdfReader(io.BytesIO(ov.getvalue())).pages[0])
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue(), total


def build(spec: dict, lang: str) -> tuple[bytes, list[dict], int]:
    """PDF bytes, fields, page count for one template in one language."""
    data = spec[lang]
    keys = spec["keys"]
    t = T[lang]
    doc = _Doc(lang, data["name"], keys)
    doc.h1(data["name"])
    single = len(data["parties"]) == 1
    for i, (key, blanks) in enumerate(data["parties"]):
        role_name = data["roles"][keys.index(key)]
        doc.h2(role_name if single else f"{t['between'] if i == 0 else t['and']} – {role_name}")
        for b in blanks:
            doc.blank(b, key)
        doc.y -= 4
    if not single:
        doc.para(t["intro"], color=MUTED)
    for n, clause in enumerate(data["clauses"], start=1):
        title, text, blanks = clause
        doc.h2(f"{n}. {title}")
        doc.para(text)
        for b in blanks:
            label, role = b[0], b[1]
            doc.blank(label, role, b[2] if len(b) > 2 else "text")
        doc.y -= 2
    doc.signatures([(k, data["roles"][i]) for i, k in enumerate(keys)])
    pdf, pages = doc.finish()
    return pdf, doc.fields, pages


# --------------------------------------------------------------------------- install
def install(force: bool = False) -> int:
    """Add or refresh the library templates. Returns how many were written."""
    if not force and Setting.get("template_library_version") == LIBRARY_VERSION:
        return 0
    n = 0
    wanted = set()
    for spec in LIBRARY:
        if spec["code"] not in ENABLED:
            continue
        for lang in LANGUAGES:
            code = f"LIB-{spec['code']}-{lang.upper()}"
            wanted.add(code)
            data = spec[lang]
            pdf, fields, pages = build(spec, lang)
            tpl = db.session.query(Template).filter_by(code=code, client_id=None).one_or_none()
            if tpl is None:
                tpl = Template(code=code, client_id=None, version=1, active=True)
                db.session.add(tpl)
            elif tpl.storage_key:
                try:
                    storage.delete(tpl.storage_key)
                except Exception:  # noqa: BLE001
                    pass
            tpl.name = data["name"]
            tpl.description = data["description"]
            tpl.category = spec["category"]
            tpl.language = lang
            tpl.fields = []
            tpl.defaults = {}
            tpl.roles = [{"key": k, "name": data["roles"][i], "role": "signer", "order": i + 1}
                         for i, k in enumerate(spec["keys"])]
            tpl.routing = "sequential"
            tpl.message = data["message"]
            tpl.storage_key = storage.save(pdf, "templates")
            tpl.sha256 = sha256_hex(pdf)
            tpl.page_count = pages
            db.session.flush()
            db.session.query(Field).filter_by(template_id=tpl.id).delete()
            for f in fields:
                db.session.add(Field(template_id=tpl.id, role_key=f["role"], type=f["type"], page=f["page"],
                                     x=round(f["x"], 5), y=round(f["y"], 5), w=round(f["w"], 5), h=round(f["h"], 5),
                                     required=f["required"], label=f["label"]))
            n += 1
    # library templates no longer offered: deleted, or retired if documents or bulk sends used them
    from ..models import BulkSend, Document
    from .purge import delete_rows

    for old in db.session.query(Template).filter(Template.client_id.is_(None), Template.code.like("LIB-%")):
        if old.code in wanted:
            continue
        used = db.session.query(Document.id).filter_by(template_id=old.id).first() is not None or \
            db.session.query(BulkSend.id).filter_by(template_id=old.id).first() is not None
        if used:
            old.active = False
        else:
            key = old.storage_key
            delete_rows(Template.__table__, [old.id], null_refs=True)
            try:
                storage.delete(key)
            except Exception:  # noqa: BLE001
                pass
    Setting.put("template_library_version", LIBRARY_VERSION)
    db.session.commit()
    return n

"""
Textes légaux par défaut de TONDE.

Ces contenus servent de repli tant qu'aucune version n'a été publiée depuis
`/legal/admin`, et de contenu initial dans l'éditeur. Ils restent dans le code
pour qu'une page légale soit toujours disponible, même sans base de données.

Les champs « À REMPLACER » doivent être complétés par le responsable légal.
Ce texte est une base de travail, pas un avis juridique.
"""
from dataclasses import dataclass

LEGAL_NAME = "[NOM LEGAL A REMPLACER]"
LEGAL_ADDRESS = "[ADRESSE POSTALE A REMPLACER]"
LEGAL_EMAIL = "[E-MAIL DE CONTACT A REMPLACER]"
UPDATED = "8 décembre 2026"


@dataclass(frozen=True)
class LegalDefault:
    title: str
    body: str


INDEX_BODY = """
<h2>Informations légales de TONDE</h2>
<p>TONDE est une plateforme de gestion des files d'attente utilisée par des institutions
et leurs guichets, et par des clients qui prennent un ticket depuis l'application mobile.</p>
<ul>
  <li><a href="/legal/privacy">Politique de confidentialité</a> — quelles données sont collectées, pourquoi et combien de temps.</li>
  <li><a href="/legal/terms">Conditions d'utilisation</a> — règles d'usage du service.</li>
  <li><a href="/legal/notice">Mentions légales</a> — éditeur, hébergeur et contact.</li>
  <li><a href="/legal/licenses">Licences et propriété intellectuelle</a>.</li>
</ul>
<p class="notice">Les champs [NOM LEGAL A REMPLACER], [ADRESSE POSTALE A REMPLACER] et
[E-MAIL DE CONTACT A REMPLACER] doivent être complétés avant mise en ligne.</p>
"""


PRIVACY_BODY = f"""
<h2>1. Responsable du traitement</h2>
<p>{LEGAL_NAME}, {LEGAL_ADDRESS}. Contact : {LEGAL_EMAIL}.</p>

<h2>2. Données collectées</h2>
<table>
<tr><th>Donnée</th><th>Quand</th><th>Pourquoi</th></tr>
<tr><td>Numéro de téléphone, nom affiché</td><td>Inscription / connexion par code OTP</td>
<td>Créer le compte et identifier le client au guichet.</td></tr>
<tr><td>Code OTP (haché, durée de vie courte)</td><td>Connexion</td>
<td>Vérifier que le numéro appartient à l'utilisateur.</td></tr>
<tr><td>Identifiant d'appareil, jetons de notification push</td><td>Connexion, enregistrement du téléphone</td>
<td>Envoyer l'avis d'appel et les rappels sur le bon appareil.</td></tr>
<tr><td>Tickets : numéro, service, agence, position, horodatages, statut</td><td>Prise et suivi d'un ticket</td>
<td>Faire fonctionner la file, estimer l'attente et informer le client.</td></tr>
<tr><td>Retours envoyés depuis l'application</td><td>Formulaire d'assistance</td>
<td>Répondre à l'utilisateur et améliorer le service.</td></tr>
<tr><td>Adresse IP, agent logiciel, journaux d'audit</td><td>Requêtes à l'API</td>
<td>Sécurité, prévention des abus et diagnostic.</td></tr>
</table>
<p>TONDE ne demande pas de données de paiement dans l'application mobile actuelle.</p>

<h2>3. Finalités</h2>
<p>Les données servent uniquement à : fournir le service de file d'attente, prévenir le client
de son appel, permettre aux guichets de vérifier l'identité du client, traiter les demandes
d'assistance, protéger le service contre les abus et respecter les obligations légales.</p>

<h2>4. Destinataires</h2>
<p>Les données sont accessibles au personnel habilité de l'institution où le ticket a été pris,
ainsi qu'aux prestataires techniques nécessaires au fonctionnement du service (hébergement,
base de données, messagerie push/SMS/e-mail). Elles ne sont pas vendues et ne sont pas
utilisées à des fins publicitaires.</p>

<h2>5. Durées de conservation</h2>
<ul>
  <li>Code OTP : quelques minutes, puis supprimé.</li>
  <li>Jetons de session et d'appareil : jusqu'à déconnexion, expiration ou suppression du compte.</li>
  <li>Tickets et historique : conservés tant que le compte est actif, puis anonymisés ou supprimés
  selon la politique de conservation en vigueur.</li>
  <li>Journaux d'audit et de sécurité : conservés le temps nécessaire à la sécurité et aux
  obligations légales applicables.</li>
</ul>

<h2>6. Vos droits</h2>
<p>Vous pouvez consulter et modifier votre profil dans l'application, demander une copie de vos
données, et supprimer votre compte depuis l'application (Profil → Supprimer mon compte) ou en
écrivant à {LEGAL_EMAIL}. La suppression anonymise les données personnelles tout en conservant,
si nécessaire, les informations comptables ou d'audit sous forme non identifiable.</p>

<h2>7. Sécurité</h2>
<p>Les échanges avec l'API utilisent HTTPS. Les mots de passe et codes OTP ne sont jamais stockés
en clair. L'accès aux fonctions de guichet est protégé par des rôles et un contrôle d'appartenance
à l'organisation.</p>

<h2>8. Mineurs</h2>
<p>Le service n'est pas destiné aux enfants de moins de 13 ans. Les institutions peuvent fixer
des règles d'âge plus strictes pour leurs propres services.</p>

<h2>9. Modifications</h2>
<p>Toute modification de cette politique sera publiée sur cette page avec une nouvelle date de
mise à jour. Pour les changements importants, les utilisateurs pourront en être informés dans
l'application.</p>

<h2>10. Contact</h2>
<p>Pour une question ou une demande relative à vos données : {LEGAL_EMAIL}.</p>
"""


TERMS_BODY = f"""
<h2>1. Objet</h2>
<p>Ces conditions régissent l'utilisation de l'application mobile TONDE, du poste de guichet et
des services associés. En créant un compte ou en prenant un ticket, vous les acceptez.</p>

<h2>2. Compte utilisateur</h2>
<p>Chaque personne dispose d'un compte identifié par son numéro de téléphone. Vous êtes
responsable de l'exactitude des informations fournies et de la garde de votre appareil.
Un seul ticket actif peut être détenu à la fois sur l'ensemble de la plateforme.</p>

<h2>3. Prise et gestion d'un ticket</h2>
<p>Le numéro et la position affichés sont ceux calculés par le serveur. Le ticket peut être
annulé, appelé, déclaré absent puis remis en file, ou terminé selon les règles de l'institution.
L'attente estimée est une prévision : elle peut changer et ne constitue pas une garantie de délai.</p>

<h2>4. Utilisation par les institutions et les agents</h2>
<p>Les comptes de guichet sont réservés au personnel habilité. Un agent ne peut agir que sur les
tickets de son périmètre. Les institutions sont responsables de l'exactitude des informations
publiées (horaires, services, coordonnées) et de l'usage fait de leurs comptes.</p>

<h2>5. Comportements interdits</h2>
<ul>
  <li>prendre des tickets de manière automatisée ou abusive sans accord ;</li>
  <li>usurper l'identité d'une autre personne ou d'un agent ;</li>
  <li>tenter d'accéder à des comptes ou à des données ne vous appartenant pas ;</li>
  <li>perturber le fonctionnement du service ou contourner les limitations de débit.</li>
</ul>
<p>En cas d'abus, l'accès peut être limité ou suspendu, et les éléments pertinents conservés
dans les journaux de sécurité.</p>

<h2>6. Disponibilité</h2>
<p>Le service dépend de la disponibilité des infrastructures et des conditions de connexion.
TONDE s'efforce d'assurer un fonctionnement continu mais ne peut garantir une disponibilité
ininterrompue. En cas d'indisponibilité de la file, l'application l'indique plutôt que d'afficher
une position fictive.</p>

<h2>7. Responsabilité</h2>
<p>TONDE fournit un outil d'organisation de file d'attente. La décision finale d'admission ou de
service appartient à l'institution. TONDE ne peut être tenue responsable d'un retard résultant
d'une panne de réseau, d'une erreur d'information fournie par l'institution ou d'une-force
majeure.</p>

<h2>8. Données personnelles</h2>
<p>Le traitement des données est décrit dans la <a href="/legal/privacy">politique de
confidentialité</a>.</p>

<h2>9. Modification des conditions</h2>
<p>Les présentes conditions peuvent être mises à jour ; la date de dernière modification figure
en haut de cette page.</p>

<h2>10. Droit applicable</h2>
<p>[DROIT APPLICABLE ET JURIDICTION COMPETENTE A REMPLACER — à définir avec le conseil juridique
de {LEGAL_NAME}.]</p>
"""


NOTICE_BODY = f"""
<h2>Editeur</h2>
<p>{LEGAL_NAME}<br>{LEGAL_ADDRESS}<br>E-mail : {LEGAL_EMAIL}</p>
<p>Immatriculation : [NUMERO D'IMMATRICULATION A REMPLACER].</p>

<h2>Hebergement</h2>
<p>[NOM DE L'HEBERGEUR A REMPLACER]<br>[ADRESSE DE L'HEBERGEUR A REMPLACER]</p>

<h2>Direction de la publication</h2>
<p>[NOM DU RESPONSABLE DE PUBLICATION A REMPLACER].</p>

<h2>Contact</h2>
<p>Pour toute question : {LEGAL_EMAIL}.</p>

<h2>Propriete intellectuelle</h2>
<p>Le nom, le logo, l'interface et le code source de TONDE sont la propriété exclusive du projet
TONDE. Toute reproduction ou utilisation non autorisée est interdite. Voir la page
<a href="/legal/licenses">Licences</a>.</p>
"""


LICENSES_BODY = f"""
<h2>Code et marque TONDE</h2>
<p>Le code source, le nom et les éléments graphiques de TONDE sont la propriété exclusive du
projet TONDE ({LEGAL_NAME}). Aucune licence d'utilisation, de copie ou de redistribution du code
n'est accordée aux utilisateurs du service. Le droit d'utiliser l'application mobile et le poste
de guichet est personnel et non transférable.</p>

<h2>Composants tiers</h2>
<p>TONDE utilise des bibliothèques et services tiers soumis à leurs propres licences, notamment :
Flutter et Dart (BSD-3-Clause), les greffons Firebase pour les notifications, FastAPI, SQLAlchemy,
PostgreSQL, Redis et les bibliothèques JavaScript du poste de guichet. La liste exacte et les
textes de licence figurent dans les fichiers de dépendances de chaque dépôt
(<code>pubspec.yaml</code>, <code>requirements.txt</code>, <code>package.json</code>).</p>

<h2>Contenu fourni par les institutions</h2>
<p>Les noms, logos, horaires et descriptions publiés par les institutions restent la propriété de
celles-ci. Elles sont seules responsables de leur exactitude et des droits qu'elles détiennent
sur ces éléments.</p>
"""


DEFAULTS: dict[str, LegalDefault] = {
    "privacy": LegalDefault("Politique de confidentialité", PRIVACY_BODY),
    "terms": LegalDefault("Conditions d'utilisation", TERMS_BODY),
    "notice": LegalDefault("Mentions legales", NOTICE_BODY),
    "licenses": LegalDefault("Licences", LICENSES_BODY),
}

SLUGS: tuple[str, ...] = tuple(DEFAULTS)

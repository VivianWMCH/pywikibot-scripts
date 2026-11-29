# -*- coding: utf-8 -*-
"""
  Copyright (C) 2026 Vivian Epiney (Wikimedia CH)

  This program is free software: you can redistribute it and/or modify
  it under the terms of the GNU Affero General Public License as published by
  the Free Software Foundation, either version 3 of the License, or
  (at your option) any later version.

  This program is distributed in the hope that it will be useful,
  but WITHOUT ANY WARRANTY; without even the implied warranty of
  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
  GNU Affero General Public License for more details.

  You should have received a copy of the GNU Affero General Public License
  along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""
"""
DicoAdoBot — Bot de relecture/nettoyage pour le Dico des Ados,
relié à Discord et propulsé par Claude (Anthropic).
"""
import os
import re
import sys
import time
import asyncio
import logging
import traceback
from datetime import datetime, timezone
from urllib.parse import quote
from functools import wraps, partial
from typing import Optional, List
from concurrent.futures import ThreadPoolExecutor

import pywikibot
import discord
import anthropic
import mwparserfromhell
import difflib
from discord import app_commands

# --- CONFIGURATION (via variables d'environnement) ---
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
if not DISCORD_TOKEN:
    raise ValueError("Erreur : La variable d'environnement 'DISCORD_TOKEN' n'est pas définie.")

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
if not ANTHROPIC_API_KEY:
    raise ValueError("Erreur : La variable d'environnement 'ANTHROPIC_API_KEY' n'est pas définie.")

DISCORD_CHANNEL_ID_STR = os.getenv("DISCORD_CHANNEL_ID", "1317111951305736254")
try:
    DISCORD_CHANNEL_ID = int(DISCORD_CHANNEL_ID_STR)
except ValueError:
    raise ValueError(f"Erreur : 'DISCORD_CHANNEL_ID' ({DISCORD_CHANNEL_ID_STR}) doit être un entier valide.")

VANDALISM_ROLE_ID = os.getenv("VANDALISM_ROLE_ID", "772094056053473310")

# Proxy settings (si nécessaire)
HTTP_PROXY = os.getenv("HTTP_PROXY")
HTTPS_PROXY = os.getenv("HTTPS_PROXY")

# Modèle Claude (centralisé)
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-4-6")

# Intervalles de surveillance
INITIAL_INTERVAL = 60
CHECK_INTERVAL = 300
ERROR_BACKOFF = 300
MAX_ERROR_BACKOFF = 3600
VANDALISM_THRESHOLD = 50
DISCORD_MAX_MSG_LENGTH = 2000
CLAUDE_TIMEOUT = 60  # Timeout en secondes pour les appels à l'API Claude

# Messages de bienvenue
WELCOME_MSG_USER = (
    "{{subst:Bienvenue}}<small>· <i class=\"fal fa-lg fa-signature\"></i></small>&nbsp;"
    "[[User:Vivian|'''Vivian''']]<small>&nbsp;<span class=\"zoom\">"
    "[[User talk:Vivian|<i class=\"far fa-lg fa-comment-dots\" style=\"vertical-align: 40%\"></i>]]"
    "</span></small>"
)
WELCOME_MSG_IP = "{{subst:Bienvenue IP}}"

# Liste des catégories autorisées (set pour des tests d'appartenance rapides)
ALLOWED_CATEGORIES = {
    "vie en société", "métiers", "communication", "informatique", "politique", "police et droit",
    "militaire", "économie", "commerce", "éducation", "transport", "moyens de transport",
    "mode et apparence", "bijoux", "coiffure", "vêtements", "sciences", "biologie", "animaux",
    "végétaux", "champignons", "microbes", "anatomie", "chimie", "physique", "astronomie",
    "météorologie", "géologie", "écologie", "mathématiques", "géographie", "histoire", "temps",
    "médecine et santé", "alimentation", "boissons", "aliments", "sports et loisirs", "arts",
    "musique", "instruments de musique", "genres musicaux", "littérature", "cinéma",
    "arts du spectacle", "danse", "théâtre", "arts plastiques", "arts graphiques", "couleurs",
    "fiction", "pensée et esprit", "sentiments", "comportement et caractère", "religion",
    "mythologie", "constructions", "objets", "langue et langage", "expressions", "figures de style",
    "conjugaison", "pronominal", "soutenu", "familier", "néologismes",
    "orthographe rectifiée", "mélioratif", "péjoratif", "uniquement au pluriel",
    "anglicismes", "mots empruntés au japonais", "autres emprunts lexicaux",
    "helvétismes", "autres régionalismes",
}

logger = logging.getLogger("DicoAdoBot")


# --------------------------------------------------------------------------- #
#  Prompts (centralisés et factorisés)
# --------------------------------------------------------------------------- #
def get_dico_rules(word: str) -> str:
    """Socle commun des règles strictes du Dico des Ados."""
    allowed_cats_str = ", ".join(sorted(ALLOWED_CATEGORIES))
    return (
        "RÈGLES STRICTES DU DICO DES ADOS (8-12 ans) :\n"
        "1. Définition (|def=) :\n"
        "   - Commence TOUJOURS par une MINUSCULE (ne reproche JAMAIS l'absence de majuscule au début !).\n"
        "   - Se termine TOUJOURS SANS PONCTUATION FINALE (ZÉRO point « . » à la fin d'une définition !).\n"
        "   - Vocabulaire simple (8-12 ans), phrases courtes, BEAUCOUP d'[[interliens]] vers des mots au singulier/infinitif (ex: [[naitre|née]], [[grand]]e).\n"
        f"   - INTERDICTION d'utiliser des mots de la même famille que « {word} » dans la définition.\n"
        "   - Si plusieurs sens : UN SENS PAR LIGNE commençant par « # » (jamais deux « # » sur la même ligne).\n"
        f"2. Exemple (|ex=) : phrase complète et concrète (MAJUSCULE au début, POINT à la fin) illustrant « {word} » (mis en '''gras'''). "
        "ZÉRO [[interlien]] dans les exemples. Un exemple par ligne commençant par « # ».\n"
        "3. Synonymes (|syn=) et Contraires (|contr=) : même classe grammaticale, mots simples "
        "courants pour des 8-12 ans. INTERDICTION ABSOLUE de proposer des mots soutenus, rares "
        "ou littéraires (ex: ne jamais proposer « nonobstant »).\n"
        "4. Mots en lien (|voir=) : cette rubrique est SPÉCIALEMENT CONÇUE pour accueillir les mots "
        f"de la même famille et dérivés de « {word} » (ex: scrupule/scrupuleusement pour scrupuleux). "
        "C'est 100 % autorisé et recommandé dans |voir=, ne le reproche JAMAIS !\n"
        "5. Catégories (|cat=) : sobriété obligatoire (1 à 3 catégories MAX, très spécifiques). "
        "Réduire un grand nombre de catégories à 1-3 est une EXCELLENTE chose. "
        f"Elles doivent provenir UNIQUEMENT de cette liste : [{allowed_cats_str}]. "
        "INTERDICTION STRICTE d'inventer ou suggérer une catégorie hors de cette liste.\n"
        "6. Contenu interdit : vulgarités, ton encyclopédique (Wikipédia), opinions, publicité.\n"
        "7. Modèles : ignore {{Media}} et {{Liens externes}}."
    )


def build_manual_prompt(page_name: str, text: str) -> str:
    return (
        f"Tu es relecteur expert du Dico des Ados (dictionnaire 8-12 ans).\n"
        f"Analyse la page « {page_name} » avec bienveillance et rigueur en suivant UNIQUEMENT ces règles :\n\n"
        f"{get_dico_rules(page_name)}\n\n"
        "FORMAT DE RÉPONSE (max 150 mots, tutoie l'auteur) :\n"
        "OK : [1-2 points forts, une ligne]\n"
        "À corriger : [uniquement les vrais problèmes violant les règles ci-dessus, en puces, ou « Aucun »]\n"
        "Suggestion : [une reformulation simple et adaptée aux 8-12 ans si nécessaire, sinon « Aucune »]\n"
        f"[Encouragement court avec « {page_name} » + émoji]\n\n"
        f"<contenu_page>\n{text[:2000]}\n</contenu_page>"
    )


def build_analysis_prompt(title: str, diff_text: str, edit_summary: str, needs_category: bool = False) -> str:
    summary_info = (
        f"<résumé_modification>"
        f"{edit_summary if edit_summary else '(aucun résumé fourni)'}"
        f"</résumé_modification>"
    )
    cat_instruction = ""
    if needs_category:
        cat_instruction = (
            "\n- Catégories : [1 à 3 catégories séparées par des virgules, choisies "
            "STRICTEMENT dans la liste autorisée ci-dessus]"
        )

    return (
        f'Tu es relecteur expert du Dico des Ados (dictionnaire 8-12 ans).\n'
        f'Analyse avec bienveillance et rigueur cette modification sur le mot « {title} » :\n'
        f"<diff>\n{diff_text}\n</diff>\n"
        f"{summary_info}\n\n"
        f"{get_dico_rules(title)}\n"
        "8. Vandalisme : suppressions massives injustifiées, insultes, spam, non-sens, "
        "article vide, mot inexistant -> augmenter fortement le risque de vandalisme.\n\n"
        "Sois direct, bienveillant et constructif. Tutoie. Ne fais JAMAIS de reproche qui "
        "contredit les règles ci-dessus. RÉPONDS EN 100 MOTS MAX, FORMAT STRICT :\n"
        "- Problème/s : [Liste à puces courte des vraies erreurs ou « Aucun »]\n"
        "- Suggestion/s : [Améliorations concrètes en mots simples 8-12 ans, ou « Aucune »]\n"
        f"- Risque de vandalisme : <0-100>%{cat_instruction} (plus RIEN ensuite!)"
    )

# --------------------------------------------------------------------------- #
#  Décorateur d'édition sécurisée
# --------------------------------------------------------------------------- #
def safe_edit(func):
    """Décorateur pour l'édition sécurisée des pages (synchrone).

    Contrat de retour uniformisé : retourne le résultat de `func`, ou `False`
    en cas d'échec définitif (jamais d'exception propagée à l'appelant).
    """
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        max_retries = 3
        for attempt in range(max_retries):
            try:
                return func(self, *args, **kwargs)
            except pywikibot.exceptions.EditConflictError:
                logger.warning("Conflit d'édition (tentative %d/%d)", attempt + 1, max_retries)
                if attempt < max_retries - 1:
                    time.sleep(5)
                    continue
                return False
            except (pywikibot.exceptions.LockedPageError,
                    pywikibot.exceptions.SpamblacklistError) as e:
                logger.error("Erreur d'édition (page verrouillée / spam) : %s", e)
                return False
            except Exception as e:
                logger.error("Erreur inattendue dans %s : %s", func.__name__, e)
                logger.error(traceback.format_exc())
                return False
        return False
    return wrapper

# --------------------------------------------------------------------------- #
#  Vue Discord (boutons de révocation et d'ajout de catégories)
# --------------------------------------------------------------------------- #
class RevertButton(discord.ui.Button):
    def __init__(self, bot, page_title: str, old_revid: int, user: str):
        super().__init__(label="Révoquer", style=discord.ButtonStyle.danger, emoji="↩️")
        self.bot = bot
        self.page_title = page_title
        self.old_revid = old_revid
        self.user_responsible = user

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_messages:
            await interaction.response.send_message(
                "Vous n'avez pas la permission de révoquer.", ephemeral=True
            )
            return

        await interaction.response.defer()
        try:
            success = await self.bot.revert_page(
                self.page_title,
                self.old_revid,
                f"Révocation des modifications de "
                f"[[User:{self.user_responsible}|{self.user_responsible}]] "
                f"(via Discord par {interaction.user.name})",
            )
            if success:
                self.disabled = True
                self.label = "Révoqué"
                self.style = discord.ButtonStyle.secondary
                await interaction.followup.edit_message(
                    message_id=interaction.message.id, view=self.view
                )
                await interaction.followup.send(
                    f"✅ La page **{self.page_title}** a été révoquée avec succès.",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send("❌ Échec de la révocation.", ephemeral=True)
        except Exception as e:
            logger.error("Erreur lors de la révocation : %s", e)
            await interaction.followup.send(f"❌ Erreur : {e}", ephemeral=True)


class CategoryButton(discord.ui.Button):
    def __init__(self, bot, page_title: str, category: str):
        super().__init__(
            label=f"|cat={category}"[:80],
            style=discord.ButtonStyle.success,
            emoji="➕",
        )
        self.bot = bot
        self.page_title = page_title
        self.category = category

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_messages:
            await interaction.response.send_message(
                "Vous n'avez pas la permission de modifier cette page.", ephemeral=True
            )
            return

        await interaction.response.defer()
        try:
            success = await self.bot.add_category_to_page(
                self.page_title, self.category, interaction.user.name
            )
            if success:
                # On désactive tous les boutons de catégorie une fois que l'un d'eux a été appliqué
                for item in self.view.children:
                    if isinstance(item, CategoryButton):
                        item.disabled = True
                        if item is self:
                            item.label = f"Catégorie « {self.category} » ajoutée"
                            item.emoji = "✅"
                        else:
                            item.style = discord.ButtonStyle.secondary

                await interaction.followup.edit_message(
                    message_id=interaction.message.id, view=self.view
                )
                await interaction.followup.send(
                    f"✅ Catégorie **{self.category}** ajoutée sur **{self.page_title}** !",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    "❌ Impossible d'ajouter la catégorie (modèle `{{Article}}` introuvable ou déjà catégorisé).",
                    ephemeral=True,
                )
        except Exception as e:
            logger.error("Erreur ajout catégorie : %s", e)
            await interaction.followup.send(f"❌ Erreur : {e}", ephemeral=True)


class PatrolView(discord.ui.View):
    def __init__(self, bot, page_title: str, old_revid: int, user: str, categories: List[str]):
        super().__init__(timeout=None)
        if old_revid > 0:
            self.add_item(RevertButton(bot, page_title, old_revid, user))
        for cat in categories[:3]:  # Max 3 boutons de catégories
            self.add_item(CategoryButton(bot, page_title, cat))


# --------------------------------------------------------------------------- #
#  Bot principal
# --------------------------------------------------------------------------- #
class DicoAdoBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

        self.site = None
        self.setup_claude()
        self.setup_monitoring()

        self.executor = ThreadPoolExecutor(max_workers=1)
        self._bot_username: Optional[str] = None

        self.stats_pages_scanned = 0
        self.stats_edits_made = 0
        self.last_reviews: List[str] = []

    async def setup_hook(self):
        """Exécuté une seule fois après le démarrage de la boucle asyncio."""
        await self.run_sync(self.setup_site)
        try:
            synced = await self.tree.sync()
            logger.info("Synchronisé %d commandes slash.", len(synced))
        except Exception as e:
            logger.error("Erreur de synchronisation des commandes : %s", e)
        self.bg_task = asyncio.create_task(self.monitor_recent_changes())
        logger.info("Tâche de surveillance démarrée via setup_hook.")

    async def on_ready(self):
        logger.info("Bot connecté à Discord en tant que %s", self.user)

    def setup_site(self):
        """Initialise la connexion MediaWiki."""
        self.site = pywikibot.Site("fr", "dicoado")
        self.robust_login()

    def setup_claude(self):
        self.client = anthropic.AsyncAnthropic(api_key=ANTHROPIC_API_KEY)

    def setup_monitoring(self):
        self.last_check = datetime.now(tz=timezone.utc)
        self.first_run = True

    # ----- Connexion ------------------------------------------------------ #
    def _reset_http_session(self):
        """Purge les cookies en mémoire et ferme les connexions TCP mortes."""
        try:
            from pywikibot.comms import http
            http.cookie_jar.clear()
            if hasattr(http, "session"):
                http.session.close()
        except Exception as e:
            logger.debug("Erreur lors du reset de session HTTP : %s", e)

    def _reinit_site(self):
        """Recrée l'objet Site depuis zéro (équivalent à un redémarrage du bot)."""
        logger.info("Réinitialisation complète de l'objet Site pywikibot...")
        old_site = self.site
        try:
            self._reset_http_session()
            # Le cache de pywikibot est le dict module-level ``pywikibot._sites``
            # avec des clés du type 'APISite:dicoado:fr:Patrouille-IA'.
            # (``pywikibot.site._sites`` n'existe pas : l'ancien code ne
            # supprimait rien et Site() renvoyait toujours le même objet.)
            cache = getattr(pywikibot, "_sites", {})
            for key in [k for k in cache if ":dicoado:fr:" in k]:
                del cache[key]
        except Exception as e:
            logger.warning("Erreur nettoyage cache Site : %s", e)
        self.site = pywikibot.Site("fr", "dicoado")
        if self.site is old_site:
            logger.warning("Site() a renvoyé l'objet en cache : réinitialisation inefficace.")
        else:
            logger.info("Objet Site recréé.")

    def ensure_logged_in(self):
        """S'assure que le bot est connecté, sinon tente de se reconnecter."""
        try:
            if not self.site.logged_in():
                logger.info("Session expirée, reconnexion...")
                if not self.robust_login():
                    raise RuntimeError("Impossible de se reconnecter à MediaWiki.")
        except RuntimeError:
            # Laisser remonter les erreurs de reconnexion sans relancer un 2e cycle
            raise
        except Exception as e:
            # Erreur inattendue lors de logged_in() : tenter une reconnexion unique
            logger.error("Erreur vérification login : %s", e)
            if not self.robust_login():
                raise RuntimeError("Impossible de se reconnecter à MediaWiki.") from e

    def robust_login(self, max_retries: int = 3) -> bool:
        for attempt in range(max_retries):
            try:
                if attempt > 0:
                    logger.info("Purge des cookies et réinitialisation de la session HTTP...")
                    self._reset_http_session()
                # Dernier recours : réinitialisation complète de l'objet Site
                if attempt == max_retries - 1:
                    logger.info("Dernière tentative : réinitialisation complète du Site...")
                    self._reinit_site()

                self.site.login()
                if self.site.logged_in():
                    self._bot_username = self.site.username()
                    logger.info("Connecté en tant que %s", self._bot_username)
                    return True
            except Exception as e:
                logger.error("Tentative de connexion %d/%d échouée : %s",
                             attempt + 1, max_retries, e)
                self._reset_http_session()
                if attempt < max_retries - 1:
                    time.sleep(10)
        logger.warning("⚠️ Échec de connexion après plusieurs tentatives")
        return False

    # ----- Helpers async -------------------------------------------------- #
    async def run_sync(self, func, *args, **kwargs):
        """Exécute une fonction synchrone (Pywikibot/API) de manière asynchrone."""
        loop = asyncio.get_running_loop()
        pfunc = partial(func, *args, **kwargs)
        return await loop.run_in_executor(self.executor, pfunc)

    @staticmethod
    def _extract_text(response) -> str:
        """Extrait le texte d'une réponse Claude de façon défensive."""
        if not response or not getattr(response, "content", None):
            return ""
        first = response.content[0]
        return getattr(first, "text", "") or ""

    async def _call_claude(self, max_tokens: int, messages: list) -> str:
        """Appel centralisé à l'API Claude avec timeout de sécurité."""
        try:
            response = await asyncio.wait_for(
                self.client.messages.create(
                    model=CLAUDE_MODEL,
                    max_tokens=max_tokens,
                    messages=messages,
                ),
                timeout=CLAUDE_TIMEOUT,
            )
            return self._extract_text(response)
        except asyncio.TimeoutError:
            logger.error("Timeout de l'appel Claude après %ds", CLAUDE_TIMEOUT)
            return ""
        except Exception as e:
            logger.error("Erreur lors de l'appel Claude : %s", e)
            return ""

    # ----- Actions Pywikibot (synchrones internes) ------------------------ #
    def _get_page_text_sync(self, page_title: str) -> Optional[str]:
        self.ensure_logged_in()
        page = pywikibot.Page(self.site, page_title)
        return page.text if page.exists() else None

    def _get_page_sync(self, page_title: str) -> pywikibot.Page:
        self.ensure_logged_in()
        return pywikibot.Page(self.site, page_title)

    def _get_old_version_sync(self, page_title: str, old_revid: int) -> str:
        self.ensure_logged_in()
        page = pywikibot.Page(self.site, page_title)
        try:
            return page.getOldVersion(old_revid) or ""
        except Exception as e:
            logger.error("Impossible de récupérer la révision %s de %s : %s",
                         old_revid, page_title, e)
            return ""

    def _get_random_page_sync(self) -> str:
        self.ensure_logged_in()
        pages = list(self.site.randompages(total=1, namespaces=0))
        return pages[0].title() if pages else ""

    @safe_edit
    def _save_page_sync(self, page: pywikibot.Page, text: str, summary: str) -> bool:
        self.ensure_logged_in()
        page.text = text
        page.save(summary)
        return True

    @safe_edit
    def _revert_page_sync(self, page_title: str, old_revid: int, summary: str) -> bool:
        self.ensure_logged_in()
        if old_revid <= 0:
            return False
        page = pywikibot.Page(self.site, page_title)
        old_text = page.getOldVersion(old_revid)
        if old_text is None:
            return False
        page.text = old_text
        page.save(summary)
        return True

    def _get_recent_changes_sync(self, start, end):
        self.ensure_logged_in()
        return list(self.site.recentchanges(
            start=start, end=end, reverse=True,
            namespaces=0, minor=False, bot=False,
        ))

    def _check_user_edit_count_sync(self, username: str) -> int:
        self.ensure_logged_in()
        return pywikibot.User(self.site, username).editCount()

    def _is_ip_sync(self, username: str) -> bool:
        self.ensure_logged_in()
        return pywikibot.User(self.site, username).isAnonymous()

    @safe_edit
    def _post_welcome_message_sync(self, username: str, message: str) -> bool:
        self.ensure_logged_in()
        talk_page = pywikibot.User(self.site, username).getUserTalkPage()
        if not talk_page.exists():
            talk_page.text = message
            talk_page.save("Bienvenue sur le Dico des Ados !")
            return True
        return False

    # ----- Wrappers asynchrones ------------------------------------------ #
    async def get_page_text(self, page_title: str) -> Optional[str]:
        return await self.run_sync(self._get_page_text_sync, page_title)

    async def get_random_page(self) -> str:
        return await self.run_sync(self._get_random_page_sync)

    async def save_page(self, page_title: str, text: str, summary: str) -> bool:
        page = await self.run_sync(self._get_page_sync, page_title)
        result = await self.run_sync(self._save_page_sync, page, text, summary)
        if result:
            self.stats_edits_made += 1
        return bool(result)

    async def revert_page(self, page_title: str, old_revid: int, summary: str) -> bool:
        result = await self.run_sync(self._revert_page_sync, page_title, old_revid, summary)
        if result:
            self.stats_edits_made += 1
        return bool(result)

    async def add_category_to_page(self, page_title: str, category: str, discord_user: str) -> bool:
        """Injecte |cat=<category> dans le modèle {{Article}} de la page."""
        text = await self.get_page_text(page_title)
        if not text:
            return False

        wikicode = mwparserfromhell.parse(text)
        modified = False
        for template in wikicode.filter_templates():
            if template.name.matches("Article"):
                if not template.has("cat") or not template.get("cat").value.strip():
                    template.add("cat", category)
                    modified = True
                break

        if not modified:
            return False

        summary = f"Ajout de la catégorie « {category} » (via Discord par {discord_user})"
        return await self.save_page(page_title, str(wikicode), summary)

    # ----- Traitement de texte ------------------------------------------- #
    def replace_apostrophes(self, text: str) -> str:
        return re.sub(r"(?<!')'(?!')", "’", text)

    def clean_text(self, text: str, page_title: Optional[str] = None) -> str:
        wikicode = mwparserfromhell.parse(text)
        for template in wikicode.filter_templates():
            if template.name.matches("Article"):
                self.clean_article_template(template, page_title)
        return str(wikicode)

    def clean_article_template(self, template, page_title: Optional[str] = None):
        if template.has("def"):
            definitions = template.get("def").value.strip()
            template.add("def", self.clean_definitions(definitions))
        if template.has("ex"):
            examples = template.get("ex").value.strip()
            template.add("ex", self.clean_examples(examples, page_title))
        if template.has("légende"):
            legend = template.get("légende").value.strip()
            template.add("légende", self.clean_legend(legend))

    def clean_definitions(self, definitions: str) -> str:
        if not definitions.strip():
            return definitions
        cleaned = []
        for line in definitions.strip().split("\n"):
            original = line.strip()
            match = re.match(r"^(#+)(\s*)", original)
            if match:
                hashes, spaces = match.group(1), match.group(2)
                d = original[len(hashes) + len(spaces):].strip()
                prefix = hashes + spaces
            else:
                d = original
                prefix = ""

            d = d.rstrip(".;,!?")
            d = self.replace_apostrophes(d)

            if d:
                if d.startswith("[[") and "]]" in d:
                    end_link = d.find("]]")
                    link_content = d[2:end_link]
                    if "|" not in link_content and link_content:
                        link_content = link_content[0].lower() + link_content[1:]
                        d = f"[[{link_content}]]{d[end_link + 2:]}"
                    elif "|" in link_content:
                        target, label = link_content.split("|", 1)
                        if label:
                            label = label[0].lower() + label[1:]
                        d = f"[[{target}|{label}]]{d[end_link + 2:]}"
                else:
                    for idx, char in enumerate(d):
                        if char.isalpha():
                            d = d[:idx] + char.lower() + d[idx + 1:]
                            break

            cleaned.append(prefix + d)
        return "\n".join(cleaned)

    def clean_examples(self, examples: str, page_title: Optional[str] = None) -> str:
        if not examples.strip():
            return examples
        cleaned = []
        for line in examples.strip().split("\n"):
            original = line.strip()
            match = re.match(r"^(#+)(\s*)(.*)", original)
            if match:
                hashes, spaces, ex = match.group(1), match.group(2), match.group(3)
            else:
                hashes, spaces, ex = "", "", original

            if not ex or "manquant}}" in ex:
                cleaned.append(original)
                continue

            # Protection des templates
            templates: List[str] = []

            def save_template(m):
                templates.append(m.group(0))
                return f"__TEMPLATE_{len(templates) - 1}__"

            ex = re.sub(r"\{\{[^{}]*\}\}", save_template, ex)
            ex = self.replace_apostrophes(ex)

            if ex:
                ex = ex[0].upper() + ex[1:]

            ex_clean = re.sub(r"(?:__TEMPLATE_\d+__\s*)+$", "", ex).rstrip()
            if not ex_clean.endswith((".", "!", "?", "…")):
                match_end = re.search(r"(\s*)(?:__TEMPLATE_\d+__\s*)+$", ex)
                if match_end:
                    insert_pos = match_end.start()
                    ex = ex[:insert_pos] + "." + ex[insert_pos:]
                else:
                    ex += "."

            for i, tmpl in enumerate(templates):
                ex = ex.replace(f"__TEMPLATE_{i}__", tmpl)

            # Suppression automatique des [[interliens]] (interdits dans les exemples)
            ex = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", ex)

            # Mise en gras du lemme (mot entier uniquement)
            if page_title and not re.search(r"'''.*?'''", ex):
                lemma = self.get_lemma(page_title)
                if lemma:
                    pattern = rf"(?<!\w)({re.escape(lemma)}s?)(?!\w)"
                    ex = re.sub(pattern, r"'''\1'''", ex, count=1, flags=re.IGNORECASE)

            cleaned.append(f"{hashes}{spaces}{ex}")
        return "\n".join(cleaned)

    def clean_legend(self, legend: str) -> str:
        if not legend.strip():
            return legend
        templates: List[str] = []

        def save_template(m):
            templates.append(m.group(0))
            return f"__TEMPLATE_{len(templates) - 1}__"

        legend = re.sub(r"\{\{[^}]+\}\}", save_template, legend)
        legend = self.replace_apostrophes(legend.strip())
        for i, tmpl in enumerate(templates):
            legend = legend.replace(f"__TEMPLATE_{i}__", tmpl)
        return legend

    def get_lemma(self, title: str) -> Optional[str]:
        if title:
            return re.sub(r"\s*\(.*?\)$", "", title).strip()
        return None

    # ----- Boucles principales ------------------------------------------- #
    async def run_bot(self):
        logger.info("Démarrage du bot de surveillance DicoAdo...")
        try:
            async with self:                      # ferme proprement la session aiohttp
                await self.start(DISCORD_TOKEN)
        except Exception as e:
            logger.error("Erreur fatale dans run_bot() : %s", e)
            raise

    async def monitor_recent_changes(self):
        await self.wait_until_ready()
        consecutive_failures = 0
        alert_sent = False
        while True:
            try:
                await self.check_recent_changes()
                if alert_sent:
                    await self._safe_discord("✅ Connexion MediaWiki rétablie, surveillance reprise.")
                consecutive_failures = 0
                alert_sent = False
                interval = INITIAL_INTERVAL if self.first_run else CHECK_INTERVAL
                self.first_run = False
                await asyncio.sleep(interval)
            except Exception as e:
                consecutive_failures += 1
                logger.error("Erreur dans la boucle principale (échec n°%d) : %s",
                             consecutive_failures, e)
                logger.error(traceback.format_exc())
                # robust_login() fait déjà purge cookies + recréation du Site :
                # inutile de refaire un login ici (ça doublait les tentatives et
                # risquait de déclencher le throttle de connexion de MediaWiki).
                if consecutive_failures == 3 and not alert_sent:
                    alert_sent = True
                    await self._safe_discord(
                        "⚠️ Patrouille-IA n'arrive plus à se connecter à DicoAdo "
                        f"({consecutive_failures} échecs). Dernière erreur : {e}"
                    )
                # Attente exponentielle : 5, 10, 20, 40 min… plafonnée à 1 h
                backoff = min(ERROR_BACKOFF * 2 ** (consecutive_failures - 1), MAX_ERROR_BACKOFF)
                logger.info("Nouvel essai dans %d min.", backoff // 60)
                await asyncio.sleep(backoff)

    async def _safe_discord(self, message: str):
        try:
            await self.send_discord_message(message)
        except Exception as e:
            logger.error("Échec d'envoi Discord : %s", e)

    async def check_recent_changes(self):
        now = datetime.now(tz=timezone.utc)
        logger.info("[%s] Vérification des modifications...", now.strftime("%H:%M:%S"))
        changes = await self.run_sync(self._get_recent_changes_sync, self.last_check, now)
        if not changes:
            logger.info("Aucune modification récente.")
            self.last_check = now
            return

        # Regroupement par titre pour éviter d'analyser 5 fois la même page
        grouped_changes = {}
        for change in changes:
            title = change.get("title")
            if not title or change.get("logtype") == "delete":
                continue
            if title not in grouped_changes:
                grouped_changes[title] = change
            else:
                # On conserve le tout premier old_revid pour avoir le diff complet,
                # mais on met à jour l'utilisateur et le résumé avec la dernière édition
                first_old_revid = grouped_changes[title].get("old_revid", 0)
                grouped_changes[title] = change
                grouped_changes[title]["old_revid"] = first_old_revid

        for change in grouped_changes.values():
            await self.process_change(change)

        self.last_check = now

    async def process_change(self, change: dict):
        title = change.get("title") if change else None
        try:
            if not change or not title:
                return
            if change.get("logtype") == "delete":
                return

            user = change.get("user") or "(inconnu)"
            comment = change.get("comment", "")

            # Anti-boucle : ignorer les modifications faites par le bot lui-même.
            if user and self._bot_username and user == self._bot_username:
                logger.debug("Modification du bot ignorée sur %s", title)
                return

            self.stats_pages_scanned += 1

            current_text = await self.get_page_text(title)
            if current_text is None:
                return

            logger.info("Traitement de %s par %s", title, user)

            # 1. Accueil
            if change.get("ns") == 0 and user:
                welcome_done = False
                is_ip = await self.run_sync(self._is_ip_sync, user)
                if is_ip:
                    welcome_done = await self.run_sync(
                        self._post_welcome_message_sync, user, WELCOME_MSG_IP
                    )
                else:
                    edit_count = await self.run_sync(self._check_user_edit_count_sync, user)
                    if edit_count == 1:
                        welcome_done = await self.run_sync(
                            self._post_welcome_message_sync, user, WELCOME_MSG_USER
                        )
                if welcome_done:
                    logger.info("Message de bienvenue envoyé à %s", user)

            # 2. Nettoyage
            cleaned_text = self.clean_text(current_text, page_title=title)
            if cleaned_text != current_text:
                saved = await self.save_page(
                    title, cleaned_text,
                    "Nettoyage automatique (apostrophes, majuscules, ponctuation)",
                )
                if saved:
                    logger.info("Page %s nettoyée", title)
                    current_text = cleaned_text

            # 3. Vérification de la présence d'une catégorie
            needs_category = ("|cat=" not in current_text and change.get("ns") == 0)

            # 4. Analyse IA (2-en-1 : analyse + suggestion de catégories)
            old_revid = change.get("old_revid", 0)
            old_text = ""
            if old_revid > 0:
                old_text = await self.run_sync(self._get_old_version_sync, title, old_revid)

            await self.analyze_and_report(
                title, old_text, current_text, user, old_revid, needs_category, comment
            )
        except Exception as e:
            logger.error("Erreur lors du traitement de %s : %s", title, e)
            logger.error(traceback.format_exc())

    async def process_page(self, page_name: str):
        """Traitement manuel d'une page."""
        try:
            self.stats_pages_scanned += 1
            text = await self.get_page_text(page_name)
            if not text:
                await self.send_discord_message(f"Page {page_name} introuvable.")
                return

            cleaned = self.clean_text(text, page_title=page_name)
            if cleaned != text:
                saved = await self.save_page(
                    page_name, cleaned,
                    "Nettoyage automatique (apostrophes, majuscules, ponctuation)",
                )
                if saved:
                    text = cleaned
                    await self.send_discord_message(f"✅ Page **{page_name}** nettoyée.")

            analysis = await self._call_claude(
                max_tokens=600,
                messages=[{"role": "user", "content": build_manual_prompt(page_name, text)}],
            )
            if not analysis:
                await self.send_discord_message(
                    f"⚠️ Réponse vide de l'IA pour **{page_name}**."
                )
                return
            await self.send_discord_message(
                f"📝 Rapport demandé pour **{page_name}** :\n{analysis}"
            )
        except Exception as e:
            logger.error("Erreur dans process_page(%s) : %s", page_name, e)
            await self.send_discord_message(f"❌ Erreur : {e}")

    async def analyze_and_report(self, title: str, old_text: str, new_text: str,
                                 user: str, old_revid: int, needs_category: bool = False,
                                 edit_summary: str = ""):
        self.last_reviews.append(
            f"[{datetime.now().strftime('%H:%M')}] **{title}** (par {user})"
        )
        if len(self.last_reviews) > 5:
            self.last_reviews.pop(0)

        diff = difflib.unified_diff(
            old_text.splitlines(), new_text.splitlines(), lineterm=""
        )
        diff_text = "\n".join(diff)

        try:
            analysis = await self._call_claude(
                max_tokens=600,
                messages=[{
                    "role": "user",
                    "content": build_analysis_prompt(title, diff_text, edit_summary, needs_category),
                }],
            )
            if not analysis:
                logger.warning("Réponse d'analyse vide pour %s", title)
                return

            # Extraction blindée des catégories (ignore gras, crochets, points finaux)
            categories: List[str] = []
            if needs_category:
                cat_match = re.search(r"-\s*\**Catégories?\**\s*:\s*(.+)", analysis, re.IGNORECASE)
                if cat_match:
                    raw_cats = [
                        c.strip().strip("[]*.").strip().lower()
                        for c in cat_match.group(1).split(",")
                    ]
                    categories = [c for c in raw_cats if c in ALLOWED_CATEGORIES]
                    analysis = re.sub(r"\n?-\s*\**Catégories?\**\s*:\s*.+", "", analysis, flags=re.IGNORECASE).strip()

            encoded_title = quote(title.replace(" ", "_"))
            summary_display = (
                f"\n📝 **Résumé** : _{edit_summary}_" if edit_summary
                else "\n📝 **Résumé** : _(aucun)_"
            )
            msg = (
                f"🔍 **Analyse des modifications récentes** pour la page "
                f"[{title}](https://fr.dicoado.org/dico/{encoded_title}) "
                f"par {user}{summary_display}\n\n{analysis}"
            )
            if categories:
                msg += "\n\n**💡 Catégories suggérées** (clique pour ajouter) :\n" + "\n".join(
                    f"- `|cat={c}`" for c in categories
                )

            channel = await self._resolve_channel()
            if not channel:
                logger.error("Salon Discord introuvable (ID %s)", DISCORD_CHANNEL_ID)
                return

            if len(msg) > DISCORD_MAX_MSG_LENGTH:
                msg = msg[:DISCORD_MAX_MSG_LENGTH - 4] + " …"

            # Création de la vue dynamique (Révoquer + Catégories)
            view = PatrolView(self, title, old_revid, user, categories)
            if view.children:
                await channel.send(msg, view=view)
            else:
                await channel.send(msg)

            match = re.search(r"Risque de vandalisme\s*:\s*[^\d\n]*(\d{1,3})\s*%", analysis, re.IGNORECASE)
            if match and int(match.group(1)) >= VANDALISM_THRESHOLD:
                await channel.send(
                    f"<@&{VANDALISM_ROLE_ID}> ⚠️ **Vandalisme probable** sur [[{title}]] !"
                )
        except Exception as e:
            logger.error("Erreur lors du rapport pour %s : %s", title, e)
            logger.error(traceback.format_exc())

    async def _resolve_channel(self) -> Optional[discord.abc.Messageable]:
        channel = self.get_channel(DISCORD_CHANNEL_ID)
        if channel:
            return channel
        try:
            return await self.fetch_channel(DISCORD_CHANNEL_ID)
        except Exception as e:
            logger.error("Impossible de récupérer le salon %s : %s", DISCORD_CHANNEL_ID, e)
            return None

    async def send_discord_message(self, message: str):
        if len(message) > DISCORD_MAX_MSG_LENGTH:
            message = message[:DISCORD_MAX_MSG_LENGTH - 4] + " …"
        channel = await self._resolve_channel()
        if channel:
            await channel.send(message)


# --------------------------------------------------------------------------- #
#  Configuration du logging
# --------------------------------------------------------------------------- #
def setup_logging():
    fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    file_handler = logging.FileHandler("dicoado_bot.log", encoding="utf-8")
    file_handler.setFormatter(fmt)
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)

    logger.setLevel(logging.INFO)
    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)


# --------------------------------------------------------------------------- #
#  Commandes slash
# --------------------------------------------------------------------------- #
bot = DicoAdoBot()


@bot.tree.command(name="verifie", description="Vérifie manuellement une page")
@app_commands.describe(page_name="Titre de la page")
async def verifie(interaction: discord.Interaction, page_name: str):
    await interaction.response.send_message(f"⏳ Vérification de **{page_name}**...")
    await bot.process_page(page_name)


@bot.tree.command(name="stat", description="Statistiques du bot")
async def stat(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"**Stats** 📊\n- Pages vues : {bot.stats_pages_scanned}\n"
        f"- Éditions auto : {bot.stats_edits_made}"
    )


@bot.tree.command(name="aide", description="Liste des commandes")
async def aide(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**Commandes** 🛠️\n`/verifie [page]`\n`/stat`\n`/alea`\n`/rc`"
    )


@bot.tree.command(name="alea", description="Page au hasard")
async def alea(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        page = await bot.get_random_page()
        if page:
            await interaction.followup.send(f"🎲 Page trouvée : **{page}**. Analyse...")
            await bot.process_page(page)
        else:
            await interaction.followup.send("Erreur : impossible de trouver une page.")
    except Exception as e:
        logger.error("Erreur dans /alea : %s", e)
        await interaction.followup.send(f"❌ Erreur : {e}")


@bot.tree.command(name="rc", description="Dernières modifications")
async def rc(interaction: discord.Interaction):
    if not bot.last_reviews:
        await interaction.response.send_message("Aucune donnée récente.")
    else:
        await interaction.response.send_message(
            "**Récents** 🕒\n" + "\n".join(bot.last_reviews)
        )


# --------------------------------------------------------------------------- #
#  Point d'entrée
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    setup_logging()
    try:
        asyncio.run(bot.run_bot())
    except KeyboardInterrupt:
        logger.info("Arrêt du bot...")

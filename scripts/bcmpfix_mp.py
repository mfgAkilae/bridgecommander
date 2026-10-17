# bcmpfix_mp - script layer of the bcmpfix multiplayer fixes (Python 1.5).
#
# Ticked by bcmpfix (dinput.dll) on the main thread; does nothing outside
# multiplayer games. Two jobs:
#
# 1. Host-authoritative torpedo hits: the host reports every torpedo hit on a
#    ship (target, shooter, world hit point). MP clients ignore their own
#    torpedo/ship collisions (DLL hook) and replay the host's hit with their
#    local copy of the torpedo at the reported point, so every player sees the
#    same hits and misses as the host, which decides the damage anyway.
#
# 2. Latency measurement for latency compensation: peers ping each other once a
#    second; the DLL advances remote ships by the one-way latency to the peer
#    their state updates come from (host: owning client, client: host).
#
# All players need this file and the DLL; the features follow bcmpfix.ini.
import App
import sys

MSG_BASE = App.MAX_MESSAGE_TYPES + 120
MSG_HIT = MSG_BASE
MSG_PING = MSG_BASE + 1
MSG_PONG = MSG_BASE + 2
MSG_DIRECT = MSG_BASE + 6   # host: "send me and the others your phaser reports directly" (direct.c)
MSG_NOHITS = MSG_BASE + 7   # host: "I do not report torpedo hits" (TorpedoHitAuthority=0)
MSG_BANKS = MSG_BASE + 5    # the phaser banks a ship's owner fires, those that hit and those whose
                            # beam is on an object (bitmasks), with the owner's sequence number;
                            # MSG_BASE + 3 (v1.5.0) and + 4 (v1.6.0) are older formats, now ignored

PING_INTERVAL_MS = 1000
LEAD_INTERVAL_MS = 500
LEAD_EXTRA_MS = 30          # half a state update interval plus about one frame
HIT_SEARCH_RADIUS = 250.0   # max distance between host hit point and local torpedo copy
WAIT_MS = 400               # how long a hit report waits for our copy of the torpedo
FIRE_LEAD_TRIM_MS = 15      # RTT/2 from our pings is about this much more than a message's latency
PREDICT_KEEP_MS = 2000      # how long a predicted hit waits for the host's report

g_idMission = None
g_bHostHasMod = 0
g_iDirectHost = -1    # net ID of the host that announced direct phaser reports
g_bHostNoHits = 0     # the host said it does not report torpedo hits (MSG_NOHITS)
g_dRtt = {}                 # net id -> smoothed round trip time in ms
g_iNextPing = 0
g_iNextLead = 0
g_dHitSent = {}             # host: torpedo id -> ms of its hit report
g_iErrors = 0
g_dPending = {}             # client: torpedo id -> [deadline ms, attempt, target id, rel x, y, z, hull]
g_lWaiting = []             # client: hit reports without a local copy yet: [deadline ms, target, shooter, rel x, y, z, hull]
g_lPredicted = []           # client: hits our own torpedo copies made: [ms, shooter id, target id, hull, matched, torpedo id]
g_dReplayed = {}            # client: torpedo id -> ms its replay started (their hits are no predictions)
g_dStats = {'predicted': 0, 'pred_ok': 0, 'pred_false': 0, 'pred_hull_diff': 0, 'hits_sent': 0, 'hits_recv': 0, 'replayed': 0, 'no_torpedo': 0, 'no_target': 0, 'expired': 0, 'lost': 0, 'retries': 0, 'infopane_skipped': 0, 'waiting': 0, 'late_found': 0, 'moved_n': 0, 'moved_sum': 0, 'moved_max': 0, 'forced': 0, 'banks_refused': 0}
g_iNextStats = 0


def Ms():
	import bcmpdll
	return bcmpdll.ms()

def Cfg(sKey):
	import bcmpdll
	return bcmpdll.config(sKey)

def DllLog(sText):
	import bcmpdll
	bcmpdll.dlllog(sText)

def Tick():
	global g_iErrors
	try:
		DoTick()
	except:
		import sys
		g_iErrors = g_iErrors + 1
		if g_iErrors <= 10:
			DllLog('bcmpfix_mp: %s %s' % (str(sys.exc_type), str(sys.exc_value)))

def DoTick():
	global g_iNextPing, g_iNextLead, g_iNextStats, g_iNextInstall
	PatchConditionInRange()
	if Ms() >= g_iNextInstall:
		g_iNextInstall = Ms() + 1000
		InstallFixes()
	if not App.g_kUtopiaModule.IsMultiplayer():
		if g_iDirectHost != -1:
			ResetDirect()
		return
	GuardInfoPane()
	LogGuards()
	pNet = App.g_kUtopiaModule.GetNetwork()
	if not pNet:
		return
	import MissionLib
	pMission = MissionLib.GetMission()
	if not pMission:
		return
	if g_idMission != pMission.GetObjID():
		Register(pMission)
	RetryWaiting()
	ExpirePending()
	ExpirePredicted()
	t = Ms()
	if t >= g_iNextPing:
		g_iNextPing = t + PING_INTERVAL_MS
		SendPings(pNet, t)
		import bcmpdll
		if App.g_kUtopiaModule.IsHost() and Cfg('DirectPhaserReports') > 0:
			(pDirect, kDirect) = NewMessage(MSG_DIRECT, 0)
			Finish(pDirect, kDirect)
			pNet.SendTGMessageToGroup('NoMe', pDirect)
		if App.g_kUtopiaModule.IsHost() and Cfg('TorpedoHitAuthority') <= 0:
			# the clients must not wait for hit reports that never come
			(pNoHits, kNoHits) = NewMessage(MSG_NOHITS, 0)
			Finish(pNoHits, kNoHits)
			pNet.SendTGMessageToGroup('NoMe', pNoHits)
		bcmpdll.netrole(App.g_kUtopiaModule.IsHost(), g_iDirectHost == pNet.GetHostID())
		if App.g_kUtopiaModule.IsHost():
			UpdateOwnedShips(pNet)
			DedicatedReady()
	if t >= g_iNextLead:
		g_iNextLead = t + LEAD_INTERVAL_MS
		if Cfg('LatencyCompensation') > 0:
			UpdateLeads(pNet)
	if Cfg('Verbose') > 0 and t >= g_iNextStats:
		g_iNextStats = t + 10000
		import bcmpdll
		DllLog('bcmpfix_mp stats %s rtt=%s torp(suppressed allowed)=%s phasers(gated charged sent)=%s direct(sent received peers)=%s' % (str(g_dStats), str(g_dRtt), bcmpdll.torpstats(), bcmpdll.phaserstats(), bcmpdll.directstats()))

# ---- join fix -------------------------------------------------------------
# The missions' RebuildInfoPane (Mission1/2/3/5Menus) runs when a player ship is
# created and uses MissionMenusShared.g_pInfoPane without checking it. A ship that
# arrives while a client joins, before the pane exists, raises AttributeError: in
# windowed mode the game then freezes in its Python debug console, in fullscreen
# ObjectCreatedHandler stops before ResetEnemyFriendlyGroups (and the small UI font
# set by RebuildInfoPane stays). Skip the rebuild while there is no pane; the game
# rebuilds the pane when it creates it.

GUARDED_MENUS = ('Multiplayer.Episode.Mission1.Mission1Menus', 'Multiplayer.Episode.Mission2.Mission2Menus',
		'Multiplayer.Episode.Mission3.Mission3Menus', 'Multiplayer.Episode.Mission5.Mission5Menus')
g_dGuarded = {}

def GuardInfoPane():
	# called by the DLL from inside the game's __import__: no import statements here
	for sName in GUARDED_MENUS:
		if g_dGuarded.has_key(sName) or not sys.modules.has_key(sName):
			continue
		pMod = sys.modules[sName]
		if pMod is None or not hasattr(pMod, 'RebuildInfoPane'):
			continue
		pMod.RebuildInfoPane = MakeInfoPaneGuard(pMod.RebuildInfoPane)
		g_dGuarded[sName] = 1
		g_lGuardLog.append('guarded %s.RebuildInfoPane' % sName)

# The menus module is often imported by the failing handler itself, so the DLL calls
# GuardInfoPane right after every import of a "...Menus" module (hook in the game's
# __import__, src/scripterr.c); the tick is only a fallback. A Python-level
# __import__ wrapper does not work here: the game's __import__ takes the caller's
# frame globals and adds a dummy fromlist when they are missing.
g_lGuardLog = []            # names guarded, logged by the next tick

def LogGuards():
	while g_lGuardLog:
		DllLog('bcmpfix_mp: %s' % g_lGuardLog[0])
		del g_lGuardLog[0]

def OnImport():
	# called by the DLL right after the game imported one of its mission or multiplayer
	# modules (src/scripterr.c), before the module registers its handlers
	GuardInfoPane()
	InstallFixes(1)

# ---- fixes of the game's multiplayer scripts (v2.1) --------------------------------
# The mission scripts register their handlers by name ('Module.Function'); the game splits
# the string at the last '.', imports the module and looks the function up at every
# dispatch (0x006E0D40), and the scripts call each other through module globals. So a
# replaced module attribute is used at once. InstallFixes runs from the DLL's import hook
# (a mission registers its handlers right after importing its menus) and once a second
# from the tick; it replaces a function only once per function object, so a module the
# game loads again (next game) is patched again. Four [Fixes] keys, default 1:
#   FixScoring    killer score, double-counted damage, projectile ship class, frag-limit
#                 end reason, damage table after a restart, self-kill (Mission 1),
#                 scoring that an exception in the kill subtitle stopped
#   FixScoreboard late joiners on every scoreboard, scoreboard order, entries of players
#                 who left
#   FixTeams      Mission 5 team lookup (KeyError), friend/foe and attacker groups, team
#                 chat by team, attacker team-kills, starbase friendly fire, starbase name
#   FixGameFlow   dedicated server open after a game, ResetLimitInfo, one END_GAME per
#                 round from the host, round clock after a restart, SpeciesToShip entry 16,
#                 MultiplayerMenus.HandleCancel, the end screen for a player joining late

M1 = 'Multiplayer.Episode.Mission1.Mission1'
M2 = 'Multiplayer.Episode.Mission2.Mission2'
M3 = 'Multiplayer.Episode.Mission3.Mission3'
M5 = 'Multiplayer.Episode.Mission5.Mission5'
MISSIONS = (M1, M2, M3, M5)
MSHARED = 'Multiplayer.MissionShared'
MMSHARED = 'Multiplayer.MissionMenusShared'
MPMENUS = 'Multiplayer.MultiplayerMenus'
SPECIES = 'Multiplayer.SpeciesToShip'
MODIFIER = 'Multiplayer.Modifier'
GAME_TEAM_CHAT = App.MAX_MESSAGE_TYPES + 2      # MultiplayerMenus.TEAM_CHAT_MESSAGE
GAME_SCORE = App.MAX_MESSAGE_TYPES + 12         # MissionShared.SCORE_MESSAGE
GAME_END_GAME = App.MAX_MESSAGE_TYPES + 13      # MissionShared.END_GAME_MESSAGE
GAME_TEAM = App.MAX_MESSAGE_TYPES + 22          # Mission2/3/5 TEAM_MESSAGE
INVALID_TEAM = 255
SCRIPT_KEYS = ('FixScoring', 'FixScoreboard', 'FixTeams', 'FixGameFlow')

g_dCfg = {}                 # the keys above, read once by the tick (not from the import hook)
g_dOrig = {}                # 'Module.Function' -> the game's function
g_dWrapper = {}             # 'Module.Function' -> our replacement
g_iNextInstall = 0
g_dShieldHits = {}          # (ship id, weapon instance id) -> game time of its shield event
g_dShipClass = {}           # ship id -> SpeciesToShip class, for projectiles of ships that are gone
g_iHitterClass = None       # DamageHandler -> GetModifier: class of the ship that fired
g_dLeft = {}                # player id -> ms when that player left
g_bEndGameSent = 0          # host: END_GAME went out this round
g_iLastEndReason = 0
g_bRoundClockPending = 0    # after a restart: the round clock starts with the first ship

def LoadCfg():
	for sKey in SCRIPT_KEYS:
		g_dCfg[sKey] = Cfg(sKey)

def On(sKey):
	# -1 (a DLL that does not know the key) counts as off
	return g_dCfg.get(sKey, -1) > 0

def Mod(sName):
	return sys.modules.get(sName)

def Stat(sKey):
	g_dStats[sKey] = g_dStats.get(sKey, 0) + 1

def DictValue(kDict, iKey, iDefault=0):
	if kDict.has_key(iKey):
		return kDict[iKey]
	return iDefault

def Replace(sModName, sFunc, fnMake):
	# fnMake(pOrig, sModName) -> replacement; once per function object
	pMod = Mod(sModName)
	if pMod is None or not hasattr(pMod, sFunc):
		return
	pCur = getattr(pMod, sFunc)
	sKey = sModName + '.' + sFunc
	if g_dWrapper.has_key(sKey) and pCur is g_dWrapper[sKey]:
		return
	pNew = fnMake(pCur, sModName)
	g_dOrig[sKey] = pCur
	g_dWrapper[sKey] = pNew
	setattr(pMod, sFunc, pNew)
	g_lGuardLog.append('fixed ' + sKey)

def InstallFixes(bFromImport=0):
	# called by the DLL from inside the game's __import__ and by the tick: no import statements
	if not g_dCfg:
		if bFromImport:
			return
		LoadCfg()
	try:
		for sM in MISSIONS:
			if On('FixScoring'):
				Replace(sM, 'DamageHandler', MakeDamageHandler)
				if sM != M5:
					Replace(sM, 'CheckFragLimit', MakeCheckFragLimit)
			if On('FixScoring') or On('FixScoreboard') or On('FixTeams'):
				Replace(sM, 'ObjectKilledHandler', MakeObjectKilledHandler)
			if On('FixScoring') or On('FixScoreboard'):
				Replace(sM, 'UpdateScore', MakeUpdateScore)
			if On('FixScoreboard') or On('FixGameFlow'):
				Replace(sM, 'InitNetwork', MakeInitNetwork)
			if On('FixScoring') or On('FixTeams') or On('FixGameFlow'):
				Replace(sM, 'RestartGame', MakeRestartGame)
			if On('FixScoreboard') or On('FixTeams'):
				Replace(sM, 'DeletePlayerHandler', MakeDeletePlayerHandler)
			if On('FixTeams') and sM != M1:
				Replace(sM, 'ProcessMessageHandler', MakeMissionMessageHandler)
			if sM == M5 and On('FixTeams'):
				Replace(sM, 'ObjectCreatedHandler', MakeM5ObjectCreated)
				Replace(sM, 'ResetEnemyFriendlyGroups', MakeM5ResetGroups)
				Replace(sM, 'IsSameTeam', MakeM5IsSameTeam)
			elif On('FixGameFlow'):
				Replace(sM, 'ObjectCreatedHandler', MakeObjectCreatedClock)
			if On('FixScoreboard'):
				Replace(sM + 'Menus', 'ComparePlayer', MakeComparePlayer)
		if On('FixScoring'):
			Replace(MODIFIER, 'GetModifier', MakeGetModifier)
		if On('FixTeams'):
			Replace(MPMENUS, 'ProcessMessageHandler', MakeMenusMessageHandler)
		if On('FixGameFlow'):
			Replace(MSHARED, 'EndGame', MakeEndGame)
			Replace(MMSHARED, 'ResetLimitInfo', MakeResetLimitInfo)
			FixHandleCancel()
			FixSpeciesTable()
	except:
		LogError('InstallFixes', sys.exc_type, sys.exc_value)

def ResetRound():
	# a new mission (Register)
	global g_bEndGameSent, g_bRoundClockPending
	g_bEndGameSent = 0
	g_bRoundClockPending = 0
	g_dShieldHits.clear()

# ---- player bookkeeping (FixScoreboard) ------------------------------------------------

def InPlayerList(iPlayerID):
	pNet = App.g_kUtopiaModule.GetNetwork()
	if not pNet:
		return 0
	if pNet.GetPlayerList().GetPlayer(iPlayerID):
		return 1
	return 0

def RecentlyLeft(iPlayerID):
	# the player left less than 5 s ago (its ship may still explode), or left and did not
	# come back: its entries must not be created again
	if not g_dLeft.has_key(iPlayerID):
		return 0
	iAge = Ms() - g_dLeft[iPlayerID]
	if iAge > 60000:
		del g_dLeft[iPlayerID]
		return 0
	if iAge < 5000:
		return 1
	if InPlayerList(iPlayerID):
		del g_dLeft[iPlayerID]
		return 0
	return 1

def ForgetPlayer(pMod, iPlayerID):
	# the game keeps a leaver's kills, deaths, score and team, and gives its ID (2..126) to a
	# later newcomer, who inherited them
	if pMod is None or iPlayerID == 0:
		return
	g_dLeft[iPlayerID] = Ms()
	for sDict in ('g_kKillsDictionary', 'g_kDeathsDictionary', 'g_kScoresDictionary', 'g_kTeamDictionary'):
		if hasattr(pMod, sDict):
			kDict = getattr(pMod, sDict)
			if kDict.has_key(iPlayerID):
				del kDict[iPlayerID]
	kDamage = pMod.g_kDamageDictionary
	for iShipID in kDamage.keys():
		pByDict = kDamage[iShipID]
		if type(pByDict) == type({}) and pByDict.has_key(iPlayerID):
			del pByDict[iPlayerID]

def BroadcastScore(pMod, iPlayerID):
	# host: one SCORE_MESSAGE with the player's current values to every client; every
	# mission (and every original client) stores them and rebuilds its list
	pNet = App.g_kUtopiaModule.GetNetwork()
	if not pNet or pMod is None:
		return
	pMessage = App.TGMessage_Create()
	pMessage.SetGuaranteed(1)
	kStream = App.TGBufferStream()
	kStream.OpenBuffer(64)
	kStream.WriteChar(chr(GAME_SCORE))
	kStream.WriteLong(iPlayerID)
	kStream.WriteLong(int(DictValue(pMod.g_kKillsDictionary, iPlayerID)))
	kStream.WriteLong(int(DictValue(pMod.g_kDeathsDictionary, iPlayerID)))
	kStream.WriteLong(int(DictValue(pMod.g_kScoresDictionary, iPlayerID)))
	pMessage.SetDataFromStream(kStream)
	pNet.SendTGMessageToGroup('NoMe', pMessage)
	kStream.CloseBuffer()

def ShipClassOf(pShip):
	# SpeciesToShip class of a ship (remembered for projectiles that outlive it)
	pSpecies = Mod(SPECIES)
	if pSpecies is None:
		return None
	try:
		iClass = pSpecies.GetClassFromSpecies(pShip.GetNetType())
	except:
		return None
	if type(iClass) != type(0):
		return None
	if len(g_dShipClass) > 256:
		g_dShipClass.clear()
	g_dShipClass[pShip.GetObjID()] = iClass
	return iClass

# ---- DamageHandler (host): double count, projectile class, self-damage ----------------

def MakeDamageHandler(pOrig, sMod):
	def DamageHandler(TGObject, pEvent, bHullDamage, pOrig=pOrig, sMod=sMod):
		global g_iHitterClass
		bSkip = 0
		try:
			if On('FixScoring'):
				bSkip = SkipDamageEvent(sMod, pEvent, bHullDamage)
				if not bSkip:
					g_iHitterClass = ProjectileShooterClass(pEvent)
		except:
			LogError('DamageHandler', sys.exc_type, sys.exc_value)
		if bSkip:
			return
		try:
			pOrig(TGObject, pEvent, bHullDamage)
		finally:
			g_iHitterClass = None
	return DamageHandler

def SkipDamageEvent(sMod, pEvent, bHullDamage):
	pShip = App.ShipClass_Cast(pEvent.GetDestination())
	if not pShip:
		return 0
	iHitter = pEvent.GetFiringPlayerID()
	# Mission 1 (free for all): hits on your own ship give no score (the team missions
	# count them negative)
	if sMod == M1 and iHitter != 0 and iHitter == pShip.GetNetPlayerID():
		Stat('self_damage')
		return 1
	# A hit that goes through the shields posts two events in the same frame: the shield
	# event with the whole damage (0x005AED90 creates it before it passes the rest on),
	# then the hull event with the rest (0x005722B0). The original counted both.
	kKey = (pShip.GetObjID(), pEvent.GetWeaponInstanceID())
	fNow = App.g_kUtopiaModule.GetGameTime()
	if bHullDamage:
		if g_dShieldHits.has_key(kKey) and g_dShieldHits[kKey] == fNow:
			Stat('damage_double')
			return 1
	else:
		if len(g_dShieldHits) > 64:
			for kOld in g_dShieldHits.keys():
				if g_dShieldHits[kOld] != fNow:
					del g_dShieldHits[kOld]
		g_dShieldHits[kKey] = fNow
	return 0

def ProjectileShooterClass(pEvent):
	# a projectile that hits after its shooter respawned: the class of the ship that fired
	# it, not of the shooter's new ship (the original asks GetShipFromPlayerID)
	pTorp = App.Torpedo_Cast(pEvent.GetSource())
	if not pTorp:
		return None
	iParent = pTorp.GetParentID()
	pShip = App.ShipClass_GetObjectByID(None, iParent)
	if pShip:
		return ShipClassOf(pShip)
	if g_dShipClass.has_key(iParent):
		return g_dShipClass[iParent]
	return None

def MakeGetModifier(pOrig, sMod):
	def GetModifier(iHitterClass, iHitClass, pOrig=pOrig):
		if g_iHitterClass is not None:
			iHitterClass = g_iHitterClass
		try:
			return pOrig(iHitterClass, iHitClass)
		except:
			# a class the table does not know (SpeciesToShip entry 16 gave a string)
			return 1.0
	return GetModifier

# ---- ObjectKilledHandler (host): killer score, self-kill, attacker budget --------------

def MakeObjectKilledHandler(pOrig, sMod):
	def ObjectKilledHandler(pObject, pEvent, pOrig=pOrig, sMod=sMod):
		lKill = (0, 0)
		try:
			lKill = BeforeKill(sMod, pEvent)
		except:
			LogError('ObjectKilledHandler', sys.exc_type, sys.exc_value)
		try:
			pOrig(pObject, pEvent)
		finally:
			try:
				AfterKill(sMod, lKill[0], lKill[1])
			except:
				LogError('ObjectKilledHandler', sys.exc_type, sys.exc_value)
	return ObjectKilledHandler

def BeforeKill(sMod, pEvent):
	pMS = Mod(MSHARED)
	if pMS is None or pMS.g_bGameOver:
		return (0, 0)
	iFiring = pEvent.GetFiringPlayerID()
	iKilled = 0
	pShip = App.ShipClass_Cast(pEvent.GetDestination())
	if pShip:
		iKilled = pShip.GetNetPlayerID()
	if sMod == M1 and On('FixScoring') and iFiring != 0 and iFiring == iKilled:
		# destroying your own ship is a death without a killer (no kill, no "X killed X")
		pEvent.SetFiringPlayerID(0)
		iFiring = 0
		Stat('self_kill')
	if sMod == M5 and On('FixTeams'):
		M5CountAttackerTeamKill(iFiring, iKilled)
	return (iFiring, iKilled)

def AfterKill(sMod, iFiring, iKilled):
	if not App.g_kUtopiaModule.IsHost():
		return
	pMod = Mod(sMod)
	if pMod is None:
		return
	if On('FixScoring') and iFiring != 0:
		# The original sends the killer's score as a local that only the damage loop sets:
		# after a kill by explosion splash or ramming (no weapon damage on the victim) the
		# clients stored 0. The host's own value follows in a SCORE message.
		BroadcastScore(pMod, iFiring)
		Stat('killer_score')
	if On('FixScoreboard') and iKilled != 0 and RecentlyLeft(iKilled):
		# the ship of a player who left exploded: no entries for that ID
		for kDict in (pMod.g_kKillsDictionary, pMod.g_kDeathsDictionary, pMod.g_kScoresDictionary):
			if kDict.has_key(iKilled):
				del kDict[iKilled]

def M5CountAttackerTeamKill(iFiring, iKilled):
	# The attackers' ship budget is the frag limit on g_kTeamKillsDictionary[1]; the original
	# counts kills by the defenders and attacker deaths without a killer, but not an
	# attacker destroyed by an attacker. Count it (the killer still gets no kill); the
	# original then sends TEAM_SCORE and checks the limit.
	pM = Mod(M5)
	if pM is None or iFiring == 0 or iKilled == 0:
		return
	dT = pM.g_kTeamDictionary
	if TeamOf(dT, iFiring) != 0 or TeamOf(dT, iKilled) != 0:
		return
	dK = pM.g_kTeamKillsDictionary
	dK[1] = DictValue(dK, 1) + 1
	Stat('attacker_teamkill')

# ---- UpdateScore (host and client): entries of leavers, UI that raised --------------

def MakeUpdateScore(pOrig, sMod):
	def UpdateScore(iFiringPlayerID, iKills, iKilledPlayerID, iDeaths, pOrig=pOrig, sMod=sMod):
		pMod = Mod(sMod)
		pMenus = Mod(sMod + 'Menus')
		if pMod is None or pMenus is None:
			pOrig(iFiringPlayerID, iKills, iKilledPlayerID, iDeaths)
			return
		bStale = On('FixScoreboard')
		if iFiringPlayerID != 0 and not (bStale and RecentlyLeft(iFiringPlayerID)):
			pMod.g_kKillsDictionary[iFiringPlayerID] = iKills
		if not (bStale and RecentlyLeft(iKilledPlayerID)):
			pMod.g_kDeathsDictionary[iKilledPlayerID] = iDeaths
		if not On('FixScoring'):
			pMod.DoKillSubtitle(iFiringPlayerID, iKilledPlayerID)
			pMenus.RebuildPlayerList()
			return
		# an exception here stopped the original ObjectKilledHandler before it sent the
		# scores and checked the frag limit
		try:
			pMod.DoKillSubtitle(iFiringPlayerID, iKilledPlayerID)
		except:
			LogError('DoKillSubtitle', sys.exc_type, sys.exc_value)
		try:
			pMenus.RebuildPlayerList()
		except:
			LogError('RebuildPlayerList', sys.exc_type, sys.exc_value)
	return UpdateScore

# ---- CheckFragLimit (host, Missions 1-3): end reason ------------------------------------

def MakeCheckFragLimit(pOrig, sMod):
	def CheckFragLimit(pOrig=pOrig, sMod=sMod):
		# the original ends a game that reached the frag limit with "score limit reached"
		pMod = Mod(sMod)
		pMS = Mod(MSHARED)
		pMMS = Mod(MMSHARED)
		if pMod is None or pMS is None or pMMS is None:
			pOrig()
			return
		if pMS.g_bGameOver:
			return
		iFragLimit = pMMS.g_iFragLimit
		if iFragLimit == -1:
			return
		iReason = -1
		if pMMS.g_iUseScoreLimit:
			kDict = pMod.g_kScoresDictionary
			if sMod != M1:
				kDict = pMod.g_kTeamScoreDictionary
			for iKey in kDict.keys():
				if kDict[iKey] >= iFragLimit * 10000:
					iReason = pMS.END_SCORE_LIMIT_REACHED
					break
		else:
			kDict = pMod.g_kKillsDictionary
			if sMod != M1:
				kDict = pMod.g_kTeamKillsDictionary
			for iKey in kDict.keys():
				if kDict[iKey] >= iFragLimit:
					iReason = pMS.END_NUM_FRAGS_REACHED
					break
		if iReason != -1:
			pMS.EndGame(iReason)
	return CheckFragLimit

# ---- ComparePlayer (every machine): scoreboard order --------------------------------

def MakeComparePlayer(pOrig, sMenus):
	def ComparePlayer(pThisPlayer, pOtherPlayer, pOrig=pOrig, sMenus=sMenus):
		# the original lists the player with fewer kills first at equal score
		pMod = Mod(sMenus[:-5])
		if pMod is None:
			return pOrig(pThisPlayer, pOtherPlayer)
		try:
			iThisID = pThisPlayer.GetNetID()
			iOtherID = pOtherPlayer.GetNetID()
			for (kDict, iSign) in ((pMod.g_kScoresDictionary, -1), (pMod.g_kKillsDictionary, -1), (pMod.g_kDeathsDictionary, 1)):
				iThis = DictValue(kDict, iThisID)
				iOther = DictValue(kDict, iOtherID)
				if iThis != iOther:
					return iSign * cmp(iThis, iOther)
			return cmp(iThisID, iOtherID)
		except:
			return 0
	return ComparePlayer

# ---- InitNetwork (host, for every player that becomes ready) ------------------------

def MakeInitNetwork(pOrig, sMod):
	def InitNetwork(iToID, pOrig=pOrig, sMod=sMod):
		pMod = Mod(sMod)
		bHost = App.g_kUtopiaModule.IsHost()
		bNew = 0
		try:
			if bHost and pMod is not None and On('FixScoreboard') and not pMod.g_kKillsDictionary.has_key(iToID):
				# the newcomer takes part from now on, so the score list it gets contains it
				# too; nothing of a former player with the same ID is left
				bNew = 1
				if g_dLeft.has_key(iToID):
					del g_dLeft[iToID]
				pMod.g_kKillsDictionary[iToID] = 0
				pMod.g_kDeathsDictionary[iToID] = 0
				pMod.g_kScoresDictionary[iToID] = 0
				if hasattr(pMod, 'g_kTeamDictionary') and pMod.g_kTeamDictionary.has_key(iToID):
					del pMod.g_kTeamDictionary[iToID]
		except:
			LogError('InitNetwork', sys.exc_type, sys.exc_value)
		r = pOrig(iToID)
		try:
			if bNew:
				# the original sends the score list only to the newcomer: the others never
				# listed it until it took part in a kill
				BroadcastScore(pMod, iToID)
				Stat('late_join_score')
			pMS = Mod(MSHARED)
			if bHost and On('FixGameFlow') and pMS is not None and pMS.g_bGameOver:
				# its mission got ready after END_GAME went out: it would fly alone until the
				# restart
				SendEndGame(iToID, g_iLastEndReason)
		except:
			LogError('InitNetwork', sys.exc_type, sys.exc_value)
		return r
	return InitNetwork

def SendEndGame(iToID, iReason):
	pNet = App.g_kUtopiaModule.GetNetwork()
	if not pNet:
		return
	pMessage = App.TGMessage_Create()
	pMessage.SetGuaranteed(1)
	kStream = App.TGBufferStream()
	kStream.OpenBuffer(16)
	kStream.WriteChar(chr(GAME_END_GAME))
	kStream.WriteInt(iReason)
	pMessage.SetDataFromStream(kStream)
	pNet.SendTGMessage(iToID, pMessage)
	kStream.CloseBuffer()

# ---- RestartGame (every machine) --------------------------------------------------------

def MakeRestartGame(pOrig, sMod):
	def RestartGame(pOrig=pOrig, sMod=sMod):
		global g_bEndGameSent, g_bRoundClockPending
		pMod = Mod(sMod)
		dTeams = None
		try:
			if pMod is not None and On('FixScoring'):
				# the original sets every entry to 0: the table grows over the rounds and a
				# reused ship ID raised AttributeError
				kDamage = pMod.g_kDamageDictionary
				for iKey in kDamage.keys():
					del kDamage[iKey]
			if pMod is not None and On('FixTeams') and hasattr(pMod, 'g_kTeamDictionary'):
				# the original puts everybody into team 0 until the players chose again
				dTeams = {}
				for iKey in pMod.g_kTeamDictionary.keys():
					dTeams[iKey] = pMod.g_kTeamDictionary[iKey]
		except:
			LogError('RestartGame', sys.exc_type, sys.exc_value)
		try:
			pOrig()
		finally:
			try:
				if dTeams is not None:
					for iKey in dTeams.keys():
						pMod.g_kTeamDictionary[iKey] = dTeams[iKey]
				if On('FixGameFlow'):
					g_bEndGameSent = 0
					pMMS = Mod(MMSHARED)
					if pMMS is not None and pMMS.g_iTimeLimit != -1:
						g_bRoundClockPending = 1
					DedicatedReady()
			except:
				LogError('RestartGame', sys.exc_type, sys.exc_value)
	return RestartGame

# ---- DeletePlayerHandler (every machine) -------------------------------------------------

def MakeDeletePlayerHandler(pOrig, sMod):
	def DeletePlayerHandler(TGObject, pEvent, pOrig=pOrig, sMod=sMod):
		try:
			if On('FixScoreboard'):
				ForgetPlayer(Mod(sMod), pEvent.GetPlayerID())
		except:
			LogError('DeletePlayerHandler', sys.exc_type, sys.exc_value)
		try:
			pOrig(TGObject, pEvent)
		finally:
			try:
				if sMod == M5 and On('FixTeams') and Mod(M5) is not None:
					M5RebuildAttackerGroup(Mod(M5))
			except:
				LogError('DeletePlayerHandler', sys.exc_type, sys.exc_value)
	return DeletePlayerHandler

# ---- teams (Missions 2, 3, 5) --------------------------------------------------------

def TeamOf(dTeams, iPlayerID):
	# a player's team, or None while no TEAM message arrived (SCORE_INIT may have put 255)
	if dTeams.has_key(iPlayerID):
		iTeam = dTeams[iPlayerID]
		if iTeam != INVALID_TEAM:
			return iTeam
	return None

def MakeMissionMessageHandler(pOrig, sMod):
	def ProcessMessageHandler(self, pEvent, pOrig=pOrig, sMod=sMod):
		cType = -1
		try:
			pMessage = pEvent.GetMessage()
			if not App.IsNull(pMessage) and pMessage.GetDataLength() >= 1:
				kStream = pMessage.GetBufferStream()
				cType = ord(kStream.ReadChar())
				kStream.Close()
		except:
			LogError('ProcessMessageHandler', sys.exc_type, sys.exc_value)
		pOrig(self, pEvent)
		if cType == GAME_TEAM:
			# a team that arrives after the ship (or changes) never reached the groups: they
			# were rebuilt only when a ship was created
			try:
				pMod = Mod(sMod)
				if pMod is not None:
					if sMod == M5:
						M5RebuildAttackerGroup(pMod)
					pMod.ResetEnemyFriendlyGroups()
			except:
				LogError('ProcessMessageHandler', sys.exc_type, sys.exc_value)
	return ProcessMessageHandler

def M5StarbaseName(pM):
	# the name the host gave the starbase (its own language file); else our own file's
	pStarbase = pM.g_pStarbase
	if pStarbase and not App.IsNull(pStarbase):
		sName = pStarbase.GetName()
		if sName:
			return sName
	pMS = Mod(MSHARED)
	if pMS is not None and pMS.g_pDatabase:
		return pMS.g_pDatabase.GetString('Starbase').GetCString()
	return None

def M5RebuildAttackerGroup(pM):
	# The starbase AI attacks the names in g_pAttackerGroup: the starbase (the host adds it in
	# CreateStarbase) and the ships of team 0. Rebuilt from the player list, so ships of
	# players who left or changed team drop out.
	pGroup = pM.g_pAttackerGroup
	pNet = App.g_kUtopiaModule.GetNetwork()
	pGame = App.MultiplayerGame_Cast(App.Game_GetCurrentGame())
	if not pGroup or not pNet or not pGame:
		return
	pGroup.RemoveAllNames()
	if App.g_kUtopiaModule.IsHost() and pM.g_pStarbase:
		sStarbase = M5StarbaseName(pM)
		if sStarbase:
			pGroup.AddName(sStarbase)
	pList = pNet.GetPlayerList()
	i = 0
	while i < pList.GetNumPlayers():
		iID = pList.GetPlayerAtIndex(i).GetNetID()
		pShip = pGame.GetShipFromPlayerID(iID)
		if pShip and TeamOf(pM.g_kTeamDictionary, iID) == 0:
			pGroup.AddName(pShip.GetName())
		i = i + 1

def MakeM5ObjectCreated(pOrig, sMod):
	def ObjectCreatedHandler(TGObject, pEvent, pOrig=pOrig):
		# the original reads g_kTeamDictionary[player] unguarded: a ship that arrives before
		# its player's TEAM message raised KeyError (on every client in the tests) and the
		# attacker and friend/foe groups were never set
		try:
			pM = Mod(M5)
			if pM is None:
				return
			pShip = App.ShipClass_Cast(pEvent.GetDestination())
			if not pShip:
				return
			if pShip.IsPlayerShip():
				pMenus = Mod(M5 + 'Menus')
				if pMenus is not None:
					pMenus.RebuildInfoPane()
				if TeamOf(pM.g_kTeamDictionary, pShip.GetNetPlayerID()) is None:
					Stat('team_unknown')
				M5RebuildAttackerGroup(pM)
				pM.ResetEnemyFriendlyGroups()
				RoundClockShipCreated(pShip)
			else:
				pSpecies = Mod(SPECIES)
				if pSpecies is not None and pShip.GetNetType() == pSpecies.FEDSTARBASE:
					pM.g_pStarbase = pShip
		except:
			LogError('M5.ObjectCreatedHandler', sys.exc_type, sys.exc_value)
	return ObjectCreatedHandler

def MakeM5ResetGroups(pOrig, sMod):
	def ResetEnemyFriendlyGroups(pOrig=pOrig):
		try:
			import MissionLib
			pM = Mod(M5)
			pMenus = Mod(M5 + 'Menus')
			pNet = App.g_kUtopiaModule.GetNetwork()
			pGame = App.MultiplayerGame_Cast(App.Game_GetCurrentGame())
			pMission = MissionLib.GetMission()
			if pM is None or pMenus is None or not pNet or not pGame or not pMission:
				return
			iOurTeam = pMenus.g_iTeam
			pEnemy = pMission.GetEnemyGroup()
			pFriendly = pMission.GetFriendlyGroup()
			pEnemy.RemoveAllNames()
			pFriendly.RemoveAllNames()
			pList = pNet.GetPlayerList()
			i = 0
			while i < pList.GetNumPlayers():
				iID = pList.GetPlayerAtIndex(i).GetNetID()
				pShip = pGame.GetShipFromPlayerID(iID)
				iTeam = TeamOf(pM.g_kTeamDictionary, iID)
				if pShip and iTeam is not None:
					if iTeam == iOurTeam:
						pFriendly.AddName(pShip.GetName())
					else:
						pEnemy.AddName(pShip.GetName())
				i = i + 1
			# the starbase under the name the host gave it (the original took the name from
			# this machine's language file)
			sStarbase = M5StarbaseName(pM)
			if sStarbase:
				if iOurTeam == 0:
					pEnemy.AddName(sStarbase)
				else:
					pFriendly.AddName(sStarbase)
		except:
			LogError('M5.ResetEnemyFriendlyGroups', sys.exc_type, sys.exc_value)
	return ResetEnemyFriendlyGroups

def MakeM5IsSameTeam(pOrig, sMod):
	def IsSameTeam(iObj1PlayerID, iObj2PlayerID, pOrig=pOrig):
		# player ID 0 is no player's ship: the starbase, which belongs to the defenders (the
		# original found no team for it, so defenders were paid for hitting it)
		pM = Mod(M5)
		if pM is None:
			return pOrig(iObj1PlayerID, iObj2PlayerID)
		iT1 = M5TeamOrStarbase(pM, iObj1PlayerID)
		iT2 = M5TeamOrStarbase(pM, iObj2PlayerID)
		if iT1 is None or iT2 is None:
			return None
		if iT1 == iT2:
			return 1
		return 0
	return IsSameTeam

def M5TeamOrStarbase(pM, iPlayerID):
	if iPlayerID == 0:
		return 1
	return TeamOf(pM.g_kTeamDictionary, iPlayerID)

def MakeMenusMessageHandler(pOrig, sMod):
	def ProcessMessageHandler(self, pEvent, pOrig=pOrig):
		bDone = 0
		try:
			bDone = TeamChatByTeam(pEvent)
		except:
			LogError('TeamChat', sys.exc_type, sys.exc_value)
		if not bDone:
			pOrig(self, pEvent)
	return ProcessMessageHandler

def TeamChatByTeam(pEvent):
	# Host: the original sends team chat to the players whose ship names are in the sender's
	# group: from a player without a ship it went to everybody, dead teammates got nothing,
	# and stale groups sent it to the other team. Here it goes by the team table. Returns 0
	# to leave the message to the original (not team chat, no teams, team unknown).
	if not App.g_kUtopiaModule.IsHost() or not On('FixTeams'):
		return 0
	import MissionLib
	pMission = MissionLib.GetMission()
	if not pMission:
		return 0
	pM = Mod(pMission.GetScript())
	if pM is None or not hasattr(pM, 'g_kTeamDictionary'):
		return 0
	pMessage = pEvent.GetMessage()
	if App.IsNull(pMessage) or pMessage.GetDataLength() < 7:
		return 0
	kStream = pMessage.GetBufferStream()
	cType = ord(kStream.ReadChar())
	iFromID = kStream.ReadLong()
	kStream.Close()
	if cType != GAME_TEAM_CHAT:
		return 0
	dTeams = pM.g_kTeamDictionary
	iTeam = TeamOf(dTeams, iFromID)
	pNet = App.g_kUtopiaModule.GetNetwork()
	if iTeam is None or not pNet:
		return 0
	pList = pNet.GetPlayerList()
	pNetPlayer = pList.GetPlayer(iFromID)
	if not pNetPlayer:
		return 1
	iHostID = pNet.GetHostID()
	bShow = 0
	i = 0
	while i < pList.GetNumPlayers():
		iID = pList.GetPlayerAtIndex(i).GetNetID()
		iHis = TeamOf(dTeams, iID)
		if iID == iHostID:
			if iHis is None or iHis == iTeam:
				bShow = 1       # the host's team, or a dedicated server without one
		elif iHis == iTeam:
			pNet.SendTGMessage(iID, pMessage.Copy())
		i = i + 1
	Stat('teamchat_by_team')
	if not bShow:
		return 1
	kStream = pMessage.GetBufferStream()
	kStream.ReadChar()
	kStream.ReadLong()
	iLen = kStream.ReadShort()
	sText = ''
	i = 0
	while i < iLen:
		sText = sText + kStream.ReadChar()
		i = i + 1
	kStream.Close()
	pSequence = App.TGSequence_Create()
	pSubtitle = App.SubtitleAction_CreateC('%s: %s' % (pNetPlayer.GetName().GetCString(), sText))
	pSubtitle.SetDuration(5.0)
	pSequence.AddAction(pSubtitle)
	pSequence.Play()
	return 1

# ---- game flow ---------------------------------------------------------------------------

def MakeEndGame(pOrig, sMod):
	def EndGame(iReason=0, pOrig=pOrig):
		# Only the host ends a game, once per round. Every machine called EndGame when its own
		# copy of the starbase wreck expired (Mission 5; a random 5-15 s per machine), so
		# the host got up to N+1 END_GAME messages; two deaths in one frame sent two.
		global g_bEndGameSent, g_iLastEndReason
		if not App.g_kUtopiaModule.IsHost():
			Stat('end_client')
			return
		if g_bEndGameSent:
			Stat('end_dup')
			return
		g_bEndGameSent = 1
		g_iLastEndReason = iReason
		pOrig(iReason)
	return EndGame

def MakeObjectCreatedClock(pOrig, sMod):
	def ObjectCreatedHandler(TGObject, pEvent, pOrig=pOrig):
		try:
			pOrig(TGObject, pEvent)
		finally:
			try:
				RoundClockShipCreated(App.ShipClass_Cast(pEvent.GetDestination()))
			except:
				LogError('ObjectCreatedHandler', sys.exc_type, sys.exc_value)
	return ObjectCreatedHandler

def RoundClockShipCreated(pShip):
	# after a restart the original counts the time limit from the Restart click, through
	# the ship selection; the round starts with its first player ship
	global g_bRoundClockPending
	if not g_bRoundClockPending or not pShip or not pShip.IsPlayerShip():
		return
	g_bRoundClockPending = 0
	pMS = Mod(MSHARED)
	pMMS = Mod(MMSHARED)
	if pMS is not None and pMMS is not None and pMMS.g_iTimeLimit != -1:
		pMS.g_iTimeLeft = pMMS.g_iTimeLimit * 60
		Stat('round_clock')

def DedicatedReady():
	# A dedicated server runs StartMission once; after EndGame's SetReadyForNewPlayers(0) it
	# parked every join (booted after 45 s) until the operator clicked Restart and Start.
	if not On('FixGameFlow') or not App.g_kUtopiaModule.IsHost() or App.g_kUtopiaModule.IsClient():
		return
	pMMS = Mod(MMSHARED)
	if pMMS is None or not pMMS.g_bGameStarted:
		return
	pGame = App.MultiplayerGame_Cast(App.Game_GetCurrentGame())
	if pGame and not pGame.IsReadyForNewPlayers():
		pGame.SetReadyForNewPlayers(1)
		DllLog('bcmpfix_mp: dedicated server accepts new players again')

def MakeResetLimitInfo(pOrig, sMod):
	def ResetLimitInfo(pOrig=pOrig):
		# the original builds pNewString only for a time limit and used it for the frag
		# limit too: NameError after a resolution change with only a frag/score limit
		try:
			pMMS = Mod(MMSHARED)
			pMS = Mod(MSHARED)
			if pMMS is None or pMS is None or not pMS.g_pDatabase:
				return
			pDB = pMS.g_pDatabase
			pMMS.g_pPlayerLimitButton.SetName(App.TGString(pDB.GetString('Num Players').GetCString() % str(pMMS.g_iPlayerLimit)))
			if pMMS.g_iTimeLimit == -1:
				pMMS.g_pTimeLimitButton.SetName(pDB.GetString('None'))
			else:
				pNew = App.TGString()
				pNew.SetString(pDB.GetString('Num Minutes').GetCString() % str(pMMS.g_iTimeLimit))
				pMMS.g_pTimeLimitButton.SetName(pNew)
			if pMMS.g_iFragLimit == -1:
				pMMS.g_pFragLimitButton.SetName(pDB.GetString('None'))
			else:
				if pMMS.g_iUseScoreLimit:
					sText = pDB.GetString('Num Points').GetCString() % str(pMMS.g_iFragLimit * 10000)
				else:
					sText = pDB.GetString('Num Frags').GetCString() % str(pMMS.g_iFragLimit)
				pNew = App.TGString()
				pNew.SetString(sText)
				pMMS.g_pFragLimitButton.SetName(pNew)
		except:
			LogError('ResetLimitInfo', sys.exc_type, sys.exc_value)
	return ResetLimitInfo

def FixHandleCancel():
	# AddEventHandlers registers MultiplayerMenus.HandleCancel for ET_CANCEL, which the
	# module never defines
	pMM = Mod(MPMENUS)
	if pMM is not None and hasattr(pMM, 'AddEventHandlers') and not hasattr(pMM, 'HandleCancel'):
		pMM.HandleCancel = MM_HandleCancel
		g_lGuardLog.append('fixed ' + MPMENUS + '.HandleCancel')

def MM_HandleCancel(pObject, pEvent):
	try:
		pObject.CallNextHandler(pEvent)
	except:
		LogError('HandleCancel', sys.exc_type, sys.exc_value)

def FixSpeciesTable():
	# entry 16 (Cardassian freighter) has five fields: side and class lookups returned the
	# species number and a string
	pS = Mod(SPECIES)
	if pS is None or not hasattr(pS, 'kSpeciesTuple'):
		return
	t = pS.kSpeciesTuple
	if len(t) > 16 and len(t[16]) == 5:
		e = t[16]
		pS.kSpeciesTuple = t[:16] + ((e[0], e[2], e[3], e[4]),) + t[17:]
		g_lGuardLog.append('fixed ' + SPECIES + '.kSpeciesTuple[16]')

def MakeInfoPaneGuard(pOrig):
	# Python 1.5 has no closures: pass the original through a default argument
	def RebuildInfoPane(pOrig=pOrig):
		import Multiplayer.MissionMenusShared
		if Multiplayer.MissionMenusShared.g_pInfoPane is None:
			g_dStats['infopane_skipped'] = g_dStats['infopane_skipped'] + 1
			return
		pOrig()
	return RebuildInfoPane

def ResetDirect():
	# nothing the last host announced carries over to the next game
	global g_iDirectHost, g_bHostNoHits
	g_iDirectHost = -1
	g_bHostNoHits = 0
	import bcmpdll
	bcmpdll.netrole(0, 0)

def Register(pMission):
	global g_idMission, g_bHostHasMod
	ResetDirect()
	g_idMission = pMission.GetObjID()
	ResetRound()
	# client: suppress local torpedo hits only once the host proved (by answering
	# a ping) that it runs bcmpfix and will report its hits
	g_bHostHasMod = 0
	import bcmpdll
	bcmpdll.authority(0)
	App.g_kEventManager.AddBroadcastPythonFuncHandler(App.ET_NETWORK_MESSAGE_EVENT, pMission, __name__ + '.OnNetMessage')
	App.g_kEventManager.AddBroadcastPythonFuncHandler(App.ET_WEAPON_HIT, pMission, __name__ + '.OnWeaponHit')
	DllLog('bcmpfix_mp: handlers registered (host=%d)' % App.g_kUtopiaModule.IsHost())

# ---- messages -------------------------------------------------------------

def NewMessage(iType, bGuaranteed):
	pMessage = App.TGMessage_Create()
	pMessage.SetGuaranteed(bGuaranteed)
	kStream = App.TGBufferStream()
	kStream.OpenBuffer(64)
	kStream.WriteChar(chr(iType))
	return (pMessage, kStream)

def Finish(pMessage, kStream):
	pMessage.SetDataFromStream(kStream)
	kStream.CloseBuffer()

def OnNetMessage(pObject, pEvent):
	try:
		pMessage = pEvent.GetMessage()
		if App.IsNull(pMessage):
			return
		kStream = pMessage.GetBufferStream()
		iType = ord(kStream.ReadChar())
		if iType == MSG_HIT:
			ReceiveHit(kStream)
		elif iType == MSG_PING:
			ReceivePing(pMessage, kStream)
		elif iType == MSG_PONG:
			ReceivePong(pMessage, kStream)
		elif iType == MSG_BANKS:
			ReceiveBanks(pMessage, kStream)
		elif iType == MSG_DIRECT:
			ReceiveDirect(pMessage)
		elif iType == MSG_NOHITS:
			ReceiveNoHits(pMessage)
		kStream.Close()
	except:
		import sys
		LogError('OnNetMessage', sys.exc_type, sys.exc_value)

# ---- phaser banks (PhaserHitAuthority) ---------------------------------------------
# The DLL watches which phaser banks of our own ship fire and which of their beams are on
# the target, and calls SendBanks at once when that changes; every other machine fires that
# ship's banks only while we fire them, and shows their hits when ours do.

def SendBanks():
	# one report per ship that changed (our own ship and, on the host, the AI ships)
	import bcmpdll
	while 1:
		sState = bcmpdll.takebanks()
		if not sState:
			return
		SendBankReport(sState)

def SendBankReport(sState):
	try:
		import bcmpdll
		if Cfg('PhaserSync') <= 0:
			return
		pNet = App.g_kUtopiaModule.GetNetwork()
		if not pNet:
			return
		lParts = string_split(sState)
		(pMessage, kStream) = NewMessage(MSG_BANKS, 1)
		import string
		kStream.WriteInt(string.atoi(lParts[0]))
		kStream.WriteInt(string.atoi(lParts[1]))
		kStream.WriteInt(string.atoi(lParts[2]))
		kStream.WriteInt(string.atoi(lParts[3]))
		kStream.WriteInt(string.atoi(lParts[4]))
		kStream.WriteInt(string.atoi(lParts[5]))
		Finish(pMessage, kStream)
		if App.g_kUtopiaModule.IsHost():
			pNet.SendTGMessageToGroup('NoMe', pMessage)
		elif g_bHostHasMod:
			pNet.SendTGMessage(pNet.GetHostID(), pMessage)
	except:
		import sys
		LogError('SendBanks', sys.exc_type, sys.exc_value)

def UpdateOwnedShips(pNet):
	# host: the ships it simulates besides its own (AI ships) report their phaser banks too
	import bcmpdll
	import string
	import Multiplayer.MissionShared
	pGame = App.MultiplayerGame_Cast(App.Game_GetCurrentGame())
	pSet = Multiplayer.MissionShared.g_pStartingSet
	if not pGame or App.IsNull(pSet):
		bcmpdll.setowned('')
		return
	dPlayers = {}
	pList = pNet.GetPlayerList()
	i = 0
	while i < pList.GetNumPlayers():
		pShip = pGame.GetShipFromPlayerID(pList.GetPlayerAtIndex(i).GetNetID())
		if pShip:
			dPlayers[pShip.GetObjID()] = 1
		i = i + 1
	lIDs = []
	pObj = pSet.GetFirstObject()
	if not App.IsNull(pObj):
		iFirst = pObj.GetObjID()
		iGuard = 0
		while iGuard < 1000 and len(lIDs) < 16:
			pShip = App.ShipClass_Cast(pObj)
			if pShip and not dPlayers.has_key(pShip.GetObjID()) and not pShip.IsDead() and pShip.GetPhaserSystem():
				lIDs.append(str(pShip.GetObjID()))
			pObj = pSet.GetNextObject(pObj.GetObjID())
			if App.IsNull(pObj) or pObj.GetObjID() == iFirst:
				break
			iGuard = iGuard + 1
	bcmpdll.setowned(string.join(lIDs))

def ReceiveNoHits(pMessage):
	# the host runs bcmpfix but does not report torpedo hits: keep the stock collisions
	global g_bHostNoHits, g_bHostHasMod
	pNet = App.g_kUtopiaModule.GetNetwork()
	if App.g_kUtopiaModule.IsHost() or not pNet or pMessage.GetFromID() != pNet.GetHostID():
		return
	if not g_bHostNoHits:
		g_bHostNoHits = 1
		g_bHostHasMod = 0
		import bcmpdll
		bcmpdll.authority(0)
		DllLog('bcmpfix_mp: the host does not report torpedo hits: own collisions decide')

def ReceiveDirect(pMessage):
	global g_iDirectHost
	pNet = App.g_kUtopiaModule.GetNetwork()
	if pNet and not App.g_kUtopiaModule.IsHost() and pMessage.GetFromID() == pNet.GetHostID():
		g_iDirectHost = pMessage.GetFromID()

# ---- Conditions.ConditionInRange (issue #27) ---------------------------------------
# The original SetObjects registers the condition's group handlers every time it runs, and
# GroupChanged runs it whenever the group changes. So every change of the group adds one more
# GroupChanged handler, and the next change runs all of them: their number doubles. Dynamic
# music watches the enemy group with such a condition; with ten players the first player had
# 100000 handlers, and every deleted object then scanned them all (seconds per frame).
# Here the handlers of a group are registered once per condition.
g_bConditionPatched = 0

def PatchConditionInRange():
	global g_bConditionPatched
	if g_bConditionPatched:
		return
	g_bConditionPatched = 1
	if Cfg('FixConditionInRange') <= 0:
		return
	try:
		import Conditions.ConditionInRange
		Conditions.ConditionInRange.ConditionInRange.SetObjects = ConditionInRange_SetObjects
		DllLog('bcmpfix_mp: ConditionInRange registers its group handlers once')
	except:
		import sys
		LogError('PatchConditionInRange', sys.exc_type, sys.exc_value)

def GroupKey(pGroup):
	# the C++ object behind a SWIG shadow (several shadows can wrap one group)
	return getattr(pGroup, 'this', None)

def ConditionInRange_SetObjects(self, sObject1, *lsObjectNames):
	pObjects = App.ObjectGroup_ForceToGroup(lsObjectNames)
	sKey = GroupKey(pObjects)
	bSameGroup = sKey is not None and self.__dict__.get('bcmp_sGroupKey') == sKey
	bSameObject = bSameGroup and self.__dict__.get('sObject1') == sObject1
	self.sObject1 = sObject1
	self.pObjects = pObjects
	if not bSameObject:
		self.pSingleObjectGroup = App.ObjectGroup()
		self.pSingleObjectGroup.AddName(self.sObject1)
	self.iNumInside = 0
	self.lsInsideObjects = []
	self.pCodeCondition.SetStatus(0)
	pEvents = App.g_kEventManager
	if not bSameGroup:
		self.pObjects.SetEventFlag(App.ObjectGroup.ENTERED_SET)
		pEvents.AddBroadcastPythonMethodHandler(App.ET_OBJECT_GROUP_OBJECT_ENTERED_SET, self.pEventHandler, 'EnteredSet', self.pObjects)
		self.pObjects.SetEventFlag(App.ObjectGroup.EXITED_SET)
		pEvents.AddBroadcastPythonMethodHandler(App.ET_OBJECT_GROUP_OBJECT_EXITED_SET, self.pEventHandler, 'ExitedSet', self.pObjects)
		self.pObjects.SetEventFlag(App.ObjectGroup.GROUP_CHANGED)
		pEvents.AddBroadcastPythonMethodHandler(App.ET_OBJECT_GROUP_CHANGED, self.pEventHandler, 'GroupChanged', self.pObjects)
		self.bcmp_sGroupKey = sKey
	if not bSameObject:
		self.pSingleObjectGroup.SetEventFlag(App.ObjectGroup.ENTERED_SET)
		pEvents.AddBroadcastPythonMethodHandler(App.ET_OBJECT_GROUP_OBJECT_ENTERED_SET, self.pEventHandler, 'EnteredSet', self.pSingleObjectGroup)
		self.pSingleObjectGroup.SetEventFlag(App.ObjectGroup.EXITED_SET)
		pEvents.AddBroadcastPythonMethodHandler(App.ET_OBJECT_GROUP_OBJECT_EXITED_SET, self.pEventHandler, 'ExitedSet', self.pSingleObjectGroup)
	self.SetupProximitySphere()

def string_split(s):
	import string
	return string.split(s)

def SentByOwner(iFrom, iShip):
	# the player's ship, or a ship of that player: after a mission restart the game can keep
	# the player's previous ship, and GetShipFromPlayerID then finds that one
	pGame = App.MultiplayerGame_Cast(App.Game_GetCurrentGame())
	if pGame:
		pShip = pGame.GetShipFromPlayerID(iFrom)
		if pShip and pShip.GetObjID() == iShip:
			return 1
	pShip = App.ShipClass_GetObjectByID(None, iShip)
	if not pShip:
		return 0
	return pShip.GetNetPlayerID() == iFrom

def ReceiveBanks(pMessage, kStream):
	import bcmpdll
	iShip = kStream.ReadInt()
	if App.g_kUtopiaModule.IsHost() and not SentByOwner(pMessage.GetFromID(), iShip):
		# a client reports only its own ship (AI ships are the host's)
		g_dStats['banks_refused'] = g_dStats['banks_refused'] + 1
		return
	iBits = kStream.ReadInt()
	iTarget = kStream.ReadInt()
	iHits = kStream.ReadInt()
	iOn = kStream.ReadInt()
	iSeq = kStream.ReadInt()
	bcmpdll.setbanks(iShip, iBits, iTarget, iHits, iOn, iSeq)
	if App.g_kUtopiaModule.IsHost():
		# a client's ship: pass it on to the other clients
		pNet = App.g_kUtopiaModule.GetNetwork()
		(pOut, kOut) = NewMessage(MSG_BANKS, 1)
		kOut.WriteInt(iShip)
		kOut.WriteInt(iBits)
		kOut.WriteInt(iTarget)
		kOut.WriteInt(iHits)
		kOut.WriteInt(iOn)
		kOut.WriteInt(iSeq)
		Finish(pOut, kOut)
		pNet.SendTGMessageToGroup('NoMe', pOut)

# ---- latency ------------------------------------------------------------------

def SendPings(pNet, t):
	if App.g_kUtopiaModule.IsHost():
		iLocal = pNet.GetLocalID()
		pList = pNet.GetPlayerList()
		i = 0
		while i < pList.GetNumPlayers():
			iID = pList.GetPlayerAtIndex(i).GetNetID()
			if iID != iLocal:
				SendPing(pNet, iID, t)
			i = i + 1
	else:
		SendPing(pNet, pNet.GetHostID(), t)

def SendPing(pNet, iTo, t):
	(pMessage, kStream) = NewMessage(MSG_PING, 0)
	kStream.WriteInt(t)
	Finish(pMessage, kStream)
	pNet.SendTGMessage(iTo, pMessage)

def ReceivePing(pMessage, kStream):
	t = kStream.ReadInt()
	pNet = App.g_kUtopiaModule.GetNetwork()
	(pReply, kOut) = NewMessage(MSG_PONG, 0)
	kOut.WriteInt(t)
	Finish(pReply, kOut)
	pNet.SendTGMessage(pMessage.GetFromID(), pReply)

def ReceivePong(pMessage, kStream):
	global g_bHostHasMod
	iRtt = Ms() - kStream.ReadInt()
	if iRtt < 0 or iRtt > 5000:
		return
	iFrom = pMessage.GetFromID()
	if g_dRtt.has_key(iFrom):
		g_dRtt[iFrom] = (g_dRtt[iFrom] * 3 + iRtt) / 4
	else:
		g_dRtt[iFrom] = iRtt
	pNet = App.g_kUtopiaModule.GetNetwork()
	if not g_bHostHasMod and not g_bHostNoHits and not App.g_kUtopiaModule.IsHost() and pNet and iFrom == pNet.GetHostID():
		g_bHostHasMod = 1
		import bcmpdll
		bcmpdll.authority(1)
		DllLog('bcmpfix_mp: host runs bcmpfix (rtt %d ms)' % iRtt)

def UpdateLeads(pNet):
	import bcmpdll
	pGame = App.MultiplayerGame_Cast(App.Game_GetCurrentGame())
	if not pGame:
		return
	pPlayer = pGame.GetPlayer()
	iOwn = App.NULL_ID
	if pPlayer:
		iOwn = pPlayer.GetObjID()
	if App.g_kUtopiaModule.IsHost():
		# updates about a client's ship come from that client
		pSet = None
		if pPlayer:
			pSet = pPlayer.GetContainingSet()
		for iID in g_dRtt.keys():
			pShip = pGame.GetShipFromPlayerID(iID)
			if pShip and pShip.GetObjID() != iOwn:
				bcmpdll.setlead(pShip.GetObjID(), g_dRtt[iID] / 2 + LEAD_EXTRA_MS)
				# a client's fire message reaches us directly
				bcmpdll.setfirelead(pShip.GetObjID(), g_dRtt[iID] / 2 - FIRE_LEAD_TRIM_MS)
				if not pSet:
					pSet = pShip.GetContainingSet()
		# after a mission restart GetShipFromPlayerID can find a player's previous ship: go by
		# each ship's own player ID too
		if not pSet:
			return
		pObj = pSet.GetFirstObject()
		if App.IsNull(pObj):
			return
		iFirst = pObj.GetObjID()
		iGuard = 0
		while iGuard < 500:
			pShip = App.ShipClass_Cast(pObj)
			if pShip and pShip.GetObjID() != iOwn:
				iID = pShip.GetNetPlayerID()
				if g_dRtt.has_key(iID):
					bcmpdll.setlead(pShip.GetObjID(), g_dRtt[iID] / 2 + LEAD_EXTRA_MS)
					bcmpdll.setfirelead(pShip.GetObjID(), g_dRtt[iID] / 2 - FIRE_LEAD_TRIM_MS)
			pObj = pSet.GetNextObject(pObj.GetObjID())
			if App.IsNull(pObj) or pObj.GetObjID() == iFirst:
				break
			iGuard = iGuard + 1
	else:
		# all state updates come from the host
		iHost = pNet.GetHostID()
		if not g_dRtt.has_key(iHost) or not pPlayer:
			return
		iLead = g_dRtt[iHost] / 2 + LEAD_EXTRA_MS
		iHop = g_dRtt[iHost] / 2 - FIRE_LEAD_TRIM_MS
		pHostShip = pGame.GetShipFromPlayerID(iHost)
		iHostShip = App.NULL_ID
		if pHostShip:
			iHostShip = pHostShip.GetObjID()
		pSet = pPlayer.GetContainingSet()
		if not pSet:
			return
		pObj = pSet.GetFirstObject()
		if App.IsNull(pObj):
			return
		iFirst = pObj.GetObjID()
		iGuard = 0
		while iGuard < 500:
			pShip = App.ShipClass_Cast(pObj)
			if pShip and pShip.GetObjID() != iOwn:
				bcmpdll.setlead(pShip.GetObjID(), iLead)
				# fire messages of other clients come through the host: two hops (we
				# assume their latency to the host is like ours)
				if pShip.GetObjID() == iHostShip:
					bcmpdll.setfirelead(pShip.GetObjID(), iHop)
				else:
					bcmpdll.setfirelead(pShip.GetObjID(), 2 * iHop)
			pObj = pSet.GetNextObject(pObj.GetObjID())
			if App.IsNull(pObj) or pObj.GetObjID() == iFirst:
				break
			iGuard = iGuard + 1

# ---- torpedo hits ---------------------------------------------------------------

# Event handlers must never raise: an uncaught exception in a game event handler
# opens the blocking "TG Python Exception Debug Console" and freezes the game.
def OnWeaponHit(pObject, pEvent):
	try:
		if App.g_kUtopiaModule.IsHost():
			SendHit(pEvent)
		else:
			pTorp = App.Torpedo_Cast(pEvent.GetSource())
			pDest = App.ShipClass_Cast(pEvent.GetDestination())
			if pTorp and g_dPending.has_key(pTorp.GetObjID()) and pDest and pDest.GetObjID() == g_dPending[pTorp.GetObjID()][2]:
				# a replayed host hit just happened locally: retire that torpedo
				del g_dPending[pTorp.GetObjID()]
				import bcmpdll
				bcmpdll.retire(pTorp.this)
				g_dStats['replayed'] = g_dStats['replayed'] + 1
			elif pTorp and pEvent.GetWeaponType() == 1 and Cfg('PredictTorpedoHits') > 0:
				RecordPrediction(pTorp, pEvent)
	except:
		import sys
		LogError('OnWeaponHit', sys.exc_type, sys.exc_value)

def LogError(sWhere, eType, eValue):
	global g_iErrors
	g_iErrors = g_iErrors + 1
	if g_iErrors <= 20:
		DllLog('bcmpfix_mp %s: %s %s' % (sWhere, str(eType), str(eValue)))

def SendHit(pEvent):
	if not App.g_kUtopiaModule.IsHost() or Cfg('TorpedoHitAuthority') <= 0:
		return
	if pEvent.GetWeaponType() != 1:
		return
	pTarget = App.ShipClass_Cast(pEvent.GetDestination())
	pTorp = App.Torpedo_Cast(pEvent.GetSource())
	if not pTarget or not pTorp:
		return
	iTorp = pTorp.GetObjID()
	t = Ms()
	# the stock collision code may apply one torpedo twice (shield, then the part that
	# bleeds through to the hull). Disruptors fire in pairs, so the events of two
	# projectiles interleave: remember every reported torpedo, not only the last one
	if g_dHitSent.has_key(iTorp) and t - g_dHitSent[iTorp] < 1000:
		return
	if len(g_dHitSent) > 64:
		for iOld in g_dHitSent.keys():
			if t - g_dHitSent[iOld] > 2000:
				del g_dHitSent[iOld]
	g_dHitSent[iTorp] = t
	# GetWorldHitPoint() is not usable from script; at hit time the torpedo sits
	# on the impact point anyway
	kP = pTorp.GetWorldLocation()
	(pMessage, kStream) = NewMessage(MSG_HIT, 1)
	kStream.WriteInt(pTarget.GetObjID())
	kStream.WriteInt(pTorp.GetParentID())
	kStream.WriteFloat(kP.GetX())
	kStream.WriteFloat(kP.GetY())
	kStream.WriteFloat(kP.GetZ())
	kStream.WriteChar(chr(pEvent.IsHullHit()))
	Finish(pMessage, kStream)
	pNet = App.g_kUtopiaModule.GetNetwork()
	if pNet:
		pNet.SendTGMessageToGroup('NoMe', pMessage)
		g_dStats['hits_sent'] = g_dStats['hits_sent'] + 1

def ReceiveHit(kStream):
	iTarget = kStream.ReadInt()
	iShooter = kStream.ReadInt()
	fX = kStream.ReadFloat()
	fY = kStream.ReadFloat()
	fZ = kStream.ReadFloat()
	iHull = ord(kStream.ReadChar())
	if App.g_kUtopiaModule.IsHost() or Cfg('TorpedoHitAuthority') <= 0:
		return
	g_dStats['hits_recv'] = g_dStats['hits_recv'] + 1
	pTarget = App.ShipClass_GetObjectByID(None, iTarget)
	if not pTarget:
		g_dStats['no_target'] = g_dStats['no_target'] + 1
		return
	if MatchPrediction(iShooter, iTarget, iHull):
		return
	# remember the impact point relative to the target: it keeps moving
	kC = pTarget.GetWorldLocation()
	lHit = [iTarget, iShooter, fX - kC.GetX(), fY - kC.GetY(), fZ - kC.GetZ(), iHull]
	if not StartReplay(pTarget, lHit):
		# The fire message of a client's torpedo comes from that client, the hit report
		# from the host, so the report can arrive before our copy exists: wait for it.
		g_lWaiting.append([Ms() + WAIT_MS] + lHit)
		g_dStats['waiting'] = g_dStats['waiting'] + 1

def RecordPrediction(pTorp, pEvent):
	# our copy of the torpedo hit a ship (DLL: PredictTorpedoHits); the host's report for
	# it will follow. The stock code may report a shield and a bleed-through hull event for
	# one torpedo: keep one entry per torpedo.
	pTarget = App.ShipClass_Cast(pEvent.GetDestination())
	if not pTarget:
		return
	iTorp = pTorp.GetObjID()
	if g_dReplayed.has_key(iTorp):
		return
	for lP in g_lPredicted:
		if lP[5] == iTorp:
			return
	g_lPredicted.append([Ms(), pTorp.GetParentID(), pTarget.GetObjID(), pEvent.IsHullHit(), 0, iTorp])
	g_dStats['predicted'] = g_dStats['predicted'] + 1

def MatchPrediction(iShooter, iTarget, iHull):
	t = Ms()
	for lP in g_lPredicted:
		if not lP[4] and lP[1] == iShooter and lP[2] == iTarget and t - lP[0] <= PREDICT_KEEP_MS:
			lP[4] = 1
			g_dStats['pred_ok'] = g_dStats['pred_ok'] + 1
			if (lP[3] != 0) != (iHull != 0):
				g_dStats['pred_hull_diff'] = g_dStats['pred_hull_diff'] + 1
			return 1
	return 0

def ExpirePredicted():
	global g_lPredicted
	t = Ms()
	if len(g_dReplayed) > 64:
		for iID in g_dReplayed.keys():
			if t - g_dReplayed[iID] > 5000:
				del g_dReplayed[iID]
	if not g_lPredicted:
		return
	lKeep = []
	for lP in g_lPredicted:
		if t - lP[0] <= PREDICT_KEEP_MS:
			lKeep.append(lP)
		elif not lP[4]:
			g_dStats['pred_false'] = g_dStats['pred_false'] + 1
			if g_dStats['pred_false'] <= 20:
				pShooter = App.ShipClass_GetObjectByID(None, lP[1])
				pTarget = App.ShipClass_GetObjectByID(None, lP[2])
				sShooter = '?'
				sTarget = '?'
				if pShooter:
					sShooter = pShooter.GetName()
				if pTarget:
					sTarget = pTarget.GetName()
				DllLog('bcmpfix_mp: predicted hit not confirmed by the host: %s on %s (%s)' % (sShooter, sTarget, ('shield', 'hull')[lP[3] != 0]))
	g_lPredicted = lKeep

def StartReplay(pTarget, lHit):
	# lHit: [target id, shooter id, rel x, rel y, rel z, hull]
	kC = pTarget.GetWorldLocation()
	pTorp = FindTorpedo(pTarget, lHit[1], kC.GetX() + lHit[2], kC.GetY() + lHit[3], kC.GetZ() + lHit[4])
	if pTorp is None:
		return 0
	g_dPending[pTorp.GetObjID()] = [Ms() + 250, 0, lHit[0], lHit[2], lHit[3], lHit[4], lHit[5]]
	g_dReplayed[pTorp.GetObjID()] = Ms()
	ReplayApproach(pTorp, pTarget, g_dPending[pTorp.GetObjID()])
	return 1

def RetryWaiting():
	global g_lWaiting
	if not g_lWaiting:
		return
	t = Ms()
	lKeep = []
	for lEntry in g_lWaiting:
		pTarget = App.ShipClass_GetObjectByID(None, lEntry[1])
		if not pTarget:
			g_dStats['no_target'] = g_dStats['no_target'] + 1
		elif StartReplay(pTarget, lEntry[1:]):
			g_dStats['late_found'] = g_dStats['late_found'] + 1
		elif t < lEntry[0]:
			lKeep.append(lEntry)
		else:
			g_dStats['no_torpedo'] = g_dStats['no_torpedo'] + 1
	g_lWaiting = lKeep

def ReplayApproach(pTorp, pTarget, lEntry):
	# Re-fly our copy into the host's impact point: start just outside it on the
	# line from the ship centre and head straight in. The stock collision code
	# (released for this torpedo only) then produces the hit within a frame.
	import bcmpdll
	import math
	kC = pTarget.GetWorldLocation()
	fRX = lEntry[3]
	fRY = lEntry[4]
	fRZ = lEntry[5]
	fLen = math.sqrt(fRX * fRX + fRY * fRY + fRZ * fRZ)
	if fLen < 0.001:
		fRX = 0.0
		fRY = 0.0
		fRZ = 1.0
		fLen = 1.0
	fNX = fRX / fLen
	fNY = fRY / fLen
	fNZ = fRZ / fLen
	kV = pTorp.GetVelocityTG()
	fSpeed = math.sqrt(kV.GetX() * kV.GetX() + kV.GetY() * kV.GetY() + kV.GetZ() * kV.GetZ())
	if fSpeed < 10.0:
		fSpeed = 10.0
	# later attempts start further out and aim a bit deeper
	fBack = fSpeed * 0.06 + 1.0 + lEntry[1] * 2.0
	fDeep = 1.0 - lEntry[1] * 0.15
	fX = kC.GetX() + fRX * fDeep
	fY = kC.GetY() + fRY * fDeep
	fZ = kC.GetZ() + fRZ * fDeep
	fSX = fX + fNX * fBack
	fSY = fY + fNY * fBack
	fSZ = fZ + fNZ * fBack
	if lEntry[1] == 0:
		# how far our copy is moved: distance between its path and the shooter's projectile
		kT = pTorp.GetWorldLocation()
		fD = math.sqrt((kT.GetX() - fSX) * (kT.GetX() - fSX) + (kT.GetY() - fSY) * (kT.GetY() - fSY) + (kT.GetZ() - fSZ) * (kT.GetZ() - fSZ))
		g_dStats['moved_n'] = g_dStats['moved_n'] + 1
		g_dStats['moved_sum'] = g_dStats['moved_sum'] + int(fD * 100)
		if fD * 100 > g_dStats['moved_max']:
			g_dStats['moved_max'] = int(fD * 100)
	pTorp.SetTranslateXYZ(fSX, fSY, fSZ)
	kNewV = App.TGPoint3()
	kNewV.SetXYZ(-fNX * fSpeed, -fNY * fSpeed, -fNZ * fSpeed)
	pTorp.SetVelocity(kNewV)
	pTorp.UpdateNodeOnly()
	# mode 1: host saw a shield hit, mode 2: hull hit - the DLL makes ours match;
	# the start point becomes the start of the hit-test segment
	if lEntry[6]:
		bcmpdll.allowhit(pTorp.GetObjID(), 2, fSX, fSY, fSZ, lEntry[2])
	else:
		bcmpdll.allowhit(pTorp.GetObjID(), 1, fSX, fSY, fSZ, lEntry[2])

def ExpirePending():
	# replays without a local hit get two more approaches; after that the
	# torpedo is retired anyway (the host decided it hit)
	if not g_dPending:
		return
	import bcmpdll
	t = Ms()
	for iID in g_dPending.keys():
		lEntry = g_dPending[iID]
		if t < lEntry[0]:
			continue
		pTorp = App.Torpedo_GetObjectByID(None, iID)
		pTarget = App.ShipClass_GetObjectByID(None, lEntry[2])
		if pTorp and pTarget and lEntry[1] < 2:
			lEntry[1] = lEntry[1] + 1
			lEntry[0] = t + 250
			g_dStats['retries'] = g_dStats['retries'] + 1
			ReplayApproach(pTorp, pTarget, lEntry)
			continue
		del g_dPending[iID]
		if pTorp and pTarget:
			# last resort: run the collision at once from outside the ship to just inside
			# the impact point, then to the centre (the host may report a point deep inside
			# the hull), then as a shield hit, so the host's hit always shows
			if ForceReplay(pTorp, pTarget, lEntry, 0.5, lEntry[6]) or ForceReplay(pTorp, pTarget, lEntry, 0.0, lEntry[6]) or ForceReplay(pTorp, pTarget, lEntry, 0.0, 0):
				# like a replayed hit: retire our copy (it may still carry damage and stay
				# inside the ship; once that ship explodes the game crashes on it)
				bcmpdll.retire(pTorp.this)
				g_dStats['forced'] = g_dStats['forced'] + 1
				continue
		if pTorp:
			if pTarget and g_dStats['expired'] < 20:
				kT = pTorp.GetWorldLocation()
				kC = pTarget.GetWorldLocation()
				fD = (kT.GetX() - kC.GetX()) * (kT.GetX() - kC.GetX()) + (kT.GetY() - kC.GetY()) * (kT.GetY() - kC.GetY()) + (kT.GetZ() - kC.GetZ()) * (kT.GetZ() - kC.GetZ())
				DllLog('bcmpfix_mp: replay expired: target %s, torpedo %.1f from its centre, host saw %s' % (pTarget.GetName(), fD ** 0.5, ('shield', 'hull')[lEntry[6] != 0]))
			bcmpdll.retire(pTorp.this)
			g_dStats['expired'] = g_dStats['expired'] + 1
		else:
			g_dStats['lost'] = g_dStats['lost'] + 1

def ForceReplay(pTorp, pTarget, lEntry, fDepth, iHull):
	import bcmpdll
	lTry = lEntry[:]
	lTry[6] = iHull
	ReplayApproach(pTorp, pTarget, lTry)
	kC = pTarget.GetWorldLocation()
	pTorp.SetTranslateXYZ(kC.GetX() + lEntry[3] * fDepth, kC.GetY() + lEntry[4] * fDepth, kC.GetZ() + lEntry[5] * fDepth)
	pTorp.UpdateNodeOnly()
	return bcmpdll.forcereplay(pTorp.this, pTarget.this)

def FindTorpedo(pTarget, iShooter, fX, fY, fZ):
	pSet = pTarget.GetContainingSet()
	if not pSet:
		return None
	pObj = pSet.GetFirstObject()
	if App.IsNull(pObj):
		return None
	iFirst = pObj.GetObjID()
	pBest = None
	fBest = HIT_SEARCH_RADIUS * HIT_SEARCH_RADIUS
	iGuard = 0
	while iGuard < 1000:
		pTorp = App.Torpedo_Cast(pObj)
		# a torpedo that already replays another hit is taken: pulse weapons fire in
		# pairs, and both reports would otherwise pick the same nearest copy
		if pTorp and pTorp.GetParentID() == iShooter and not g_dPending.has_key(pTorp.GetObjID()):
			kP = pTorp.GetWorldLocation()
			fDX = kP.GetX() - fX
			fDY = kP.GetY() - fY
			fDZ = kP.GetZ() - fZ
			fD = fDX * fDX + fDY * fDY + fDZ * fDZ
			if fD < fBest:
				fBest = fD
				pBest = pTorp
		pObj = pSet.GetNextObject(pObj.GetObjID())
		if App.IsNull(pObj) or pObj.GetObjID() == iFirst:
			break
		iGuard = iGuard + 1
	return pBest


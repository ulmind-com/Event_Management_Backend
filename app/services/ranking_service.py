from typing import List, Dict, Any
import logging

logger = logging.getLogger(__name__)

class RankingService:
    @staticmethod
    def normalize_scores(raw_score: float, max_possible: float) -> float:
        if max_possible <= 0:
            return 0.0
        return min((raw_score / max_possible) * 100, 100.0)

    @staticmethod
    def calculate_final_score(
        participant_id: str,
        audience_votes: int,
        max_audience_votes: int,
        judge_score: float,
        max_judge_score: float,
        audience_enabled: bool,
        judge_enabled: bool,
        audience_weight: float,
        judge_weight: float
    ) -> Dict[str, Any]:
        """
        Authoritative service to calculate a single participant's final ranking score.
        """
        norm_audience = RankingService.normalize_scores(float(audience_votes), float(max_audience_votes)) if max_audience_votes > 0 else 0.0
        
        # If max_judge_score <= 0 or not configured, normalize against 100 or use raw judge_score
        effective_max_judge = max_judge_score if max_judge_score > 0 else (100.0 if judge_score <= 100.0 else judge_score)
        norm_judge = RankingService.normalize_scores(judge_score, effective_max_judge) if effective_max_judge > 0 else judge_score
        
        final_score = 0.0
        ranking_mode = "UNKNOWN"

        if audience_enabled and not judge_enabled:
            ranking_mode = "AUDIENCE_VOTING_ONLY"
            final_score = norm_audience if max_audience_votes > 0 else float(audience_votes)

        elif not audience_enabled and judge_enabled:
            ranking_mode = "JUDGES_SCORE_ONLY"
            # Preserve exact judge score instead of scaling to 0-100%
            final_score = float(judge_score)

        elif audience_enabled and judge_enabled:
            ranking_mode = "COMBINED_AUDIENCE_AND_JUDGES"
            if max_audience_votes <= 0 or audience_votes <= 0:
                # When 0 audience votes exist (e.g., offline judging or no votes recorded), preserve raw judge score
                # instead of scaling judge_score by judge_weight * (judge_score / max_judge)
                final_score = float(judge_score)
            else:
                # Ensure weights are applied as fractions
                a_frac = audience_weight if audience_weight <= 1.0 else (audience_weight / 100.0)
                j_frac = judge_weight if judge_weight <= 1.0 else (judge_weight / 100.0)
                if a_frac == 0 and j_frac == 0:
                    a_frac, j_frac = 0.5, 0.5

                final_score = (norm_audience * a_frac) + (norm_judge * j_frac)
        else:
            # Fallback when explicit flags are not set on comp document
            if judge_score > 0 and audience_votes > 0:
                ranking_mode = "COMBINED_AUDIENCE_AND_JUDGES"
                final_score = (norm_audience * 0.5) + (norm_judge * 0.5)
            elif judge_score > 0:
                ranking_mode = "JUDGES_SCORE_ONLY"
                final_score = float(judge_score)
            elif audience_votes > 0:
                ranking_mode = "AUDIENCE_VOTING_ONLY"
                final_score = float(audience_votes)
            else:
                ranking_mode = "UNKNOWN"
                final_score = 0.0

        # Safety: If final score evaluated to 0.0 but user has actual enabled points, don't drop points to zero
        if final_score <= 0.0:
            neither_flag = not audience_enabled and not judge_enabled
            if judge_score > 0 and (judge_enabled or neither_flag):
                final_score = float(judge_score)
            elif audience_votes > 0 and (audience_enabled or neither_flag):
                final_score = float(audience_votes)
        
        return {
            "participant_id": participant_id,
            "raw_audience_votes": audience_votes,
            "normalized_audience_score": norm_audience,
            "raw_judge_score": judge_score,
            "normalized_judge_score": norm_judge,
            "final_score": round(final_score, 2),
            "total_score": round(final_score, 2),
            "score": round(final_score, 2),
            "points": round(final_score, 2),
            "audience_weight": audience_weight,
            "judge_weight": judge_weight,
            "ranking_mode": ranking_mode
        }

    @staticmethod
    def calculate_leaderboard(
        participants: List[Dict[str, Any]], 
        max_audience_votes: int, 
        max_judge_score: float,
        comp_settings: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """
        Calculates and sorts a leaderboard for multiple participants.
        `participants` must contain: participant_id, audience_votes, judge_score.
        """
        leaderboard = []
        is_offline_comp = bool(
            comp_settings.get("is_offline", False)
            or str(comp_settings.get("event_mode", "")).upper() == "OFFLINE"
        )
        effective_audience_enabled = False if is_offline_comp else comp_settings.get("audience_voting_enabled", False)

        for p in participants:
            result = RankingService.calculate_final_score(
                participant_id=p["participant_id"],
                audience_votes=p.get("audience_votes", 0),
                max_audience_votes=max_audience_votes,
                judge_score=p.get("judge_score", 0.0),
                max_judge_score=max_judge_score,
                audience_enabled=effective_audience_enabled,
                judge_enabled=comp_settings.get("judge_scoring_enabled", False),
                audience_weight=comp_settings.get("audience_vote_weight", 0.0),
                judge_weight=comp_settings.get("judge_score_weight", 0.0)
            )
            # Add user details if provided
            if "name" in p: result["name"] = p["name"]
            if "email" in p: result["email"] = p["email"]
            if "profile_photo" in p: result["profile_photo"] = p["profile_photo"]
            if "audience_votes" in p: result["audience_votes"] = p["audience_votes"]
            if "judge_score" in p: result["judge_score"] = p["judge_score"]
            if "is_verified" in p: result["is_verified"] = p["is_verified"]
            if "verified_badge" in p: result["verified_badge"] = p["verified_badge"]
            if "verified_tick" in p: result["verified_tick"] = p["verified_tick"]
            if "category" in p: result["category"] = p["category"]
            if "user_email" in p: result["user_email"] = p["user_email"]
            if "avatar" in p: result["avatar"] = p["avatar"]
            if "round_status" in p: result["round_status"] = p["round_status"]
            if "registration_reference" in p: result["registration_reference"] = p["registration_reference"]
            if "registration_id" in p: result["registration_id"] = p["registration_id"]
            if "judge_details" in p: result["judge_details"] = p["judge_details"]
            if "judge_score_count" in p: result["judge_score_count"] = p["judge_score_count"]
            if "comments" in p: result["comments"] = p["comments"]
            if "is_present" in p: result["is_present"] = p["is_present"]
            if "attendance_status" in p: result["attendance_status"] = p["attendance_status"]
            if "submission_id" in p: result["submission_id"] = p["submission_id"]
            if "artwork_url" in p: result["artwork_url"] = p["artwork_url"]
            if "primary_image_url" in p: result["primary_image_url"] = p["primary_image_url"]
            if "image_urls" in p: result["image_urls"] = p["image_urls"]
            if "files" in p: result["files"] = p["files"]
            if "title" in p: result["title"] = p["title"]
            result["total_score"] = result.get("total_score", result["final_score"])
            result["score"] = result.get("score", result["final_score"])
            result["points"] = result.get("points", result["final_score"])
            
            leaderboard.append(result)
            
        # Sort descending by final_score, then raw_audience_votes
        leaderboard.sort(key=lambda x: (x["final_score"], x.get("raw_audience_votes", 0)), reverse=True)
        
        # Assign ranks
        for idx, item in enumerate(leaderboard, 1):
            item["rank"] = idx
            
        return leaderboard

    @staticmethod
    def calculate_category_leaderboards(leaderboard: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
        """
        Groups participants by category and calculates category-specific ranks.
        Returns a dict mapping category name to sorted participant list with rank 1, 2, 3...
        """
        category_map: Dict[str, List[Dict[str, Any]]] = {}
        for p in leaderboard:
            cat = p.get("category") or "General"
            if cat not in category_map:
                category_map[cat] = []
            category_map[cat].append(dict(p))

        for cat, participants in category_map.items():
            participants.sort(key=lambda x: x.get("final_score", 0.0), reverse=True)
            current_rank = 1
            for idx, item in enumerate(participants):
                if idx > 0 and item.get("final_score") == participants[idx - 1].get("final_score"):
                    item["category_rank"] = participants[idx - 1]["category_rank"]
                    item["rank"] = participants[idx - 1]["rank"]
                else:
                    item["category_rank"] = current_rank
                    item["rank"] = current_rank
                current_rank += 1

        return category_map

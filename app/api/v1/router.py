from fastapi import APIRouter
from app.api.v1.routes import admin, admin_insights, applications, auth, chat, documents, ephemeral, knowledge, profile, utils
from app.api.v1.routes import evaluation
from app.api.v1.routes import usage as usage_routes
from app.api.v1.routes import crawler
from app.api.v1.routes import files
from app.api.v1.routes import jobs
from app.api.v1.routes import interview
from app.api.v1.routes import plans
from app.api.v1.routes import analytics
from app.api.v1.routes import support
from app.api.v1.routes import extension
from app.api.v1.routes import provisioning
from app.api.v1.routes import answers
from app.api.v1.routes import kits
from app.api.v1.routes import auto_apply
from app.api.v1.routes import application_actions
from app.api.v1.routes import resume_templates
from app.api.v1.routes import email as email_routes
from app.api.v1.routes import email_admin
from app.api.v1.routes import admin_auto_apply
from app.api.v1.routes import linkedin_profile
from app.api.v1.routes import resume_editor
from app.api.v1.routes import application_resume
from app.recruiter.api.router import recruiter_router

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(resume_editor.router)
api_router.include_router(profile.router)
api_router.include_router(knowledge.router)
api_router.include_router(application_resume.router)
api_router.include_router(applications.router)
api_router.include_router(chat.router)
api_router.include_router(documents.router)
api_router.include_router(admin.router)
api_router.include_router(admin_insights.router)
api_router.include_router(admin_auto_apply.router)
api_router.include_router(ephemeral.router)
api_router.include_router(utils.router)
api_router.include_router(evaluation.router)
api_router.include_router(crawler.router)
api_router.include_router(files.router)
api_router.include_router(jobs.router)
api_router.include_router(interview.router)
api_router.include_router(plans.router)
api_router.include_router(usage_routes.router)
api_router.include_router(analytics.router)
api_router.include_router(support.router)
api_router.include_router(extension.router)
api_router.include_router(linkedin_profile.router)
api_router.include_router(provisioning.router)
api_router.include_router(answers.router)
api_router.include_router(kits.router)
api_router.include_router(auto_apply.router)
api_router.include_router(application_actions.router)
api_router.include_router(resume_templates.router)
api_router.include_router(email_routes.router)
api_router.include_router(email_admin.router)
api_router.include_router(recruiter_router)
